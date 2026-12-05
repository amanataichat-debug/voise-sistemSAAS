/**
 * Сотрудники кабинета (ветка 1811-niche-admin-speed): /static/team.html.
 *
 * Владелец добавляет до 10 сотрудников: имя, должность, email (логин), телефон, пароль и разделы
 * (чаты, клиенты, запись, мастера и график, каталог, аналитика). Место — 150 сом в месяц с кошелька,
 * списывается сразу. После добавления и смены пароля — окно «Доступ сотрудника»: email, пароль,
 * «Скопировать» и «Отправить в WhatsApp». API — /api/team (backend/api/team.py).
 */
(function () {
  'use strict';

  var root = null;
  var st = { data: null, busy: false };
  var PERM_ICONS = { inbox: 'inbox', crm: 'users', booking: 'calendar', booking_setup: 'clock', booking_own: 'user-round', orders: 'shopping-cart', catalog: 'package', analytics: 'chart-column', finance: 'banknote', activity: 'history', team: 'users' };
  var MASTER = 'booking_own';   // «Свой журнал (мастер)» — ни с чем не совмещается (сервер проверяет то же)
  // Готовые роли. Мастер — только свой журнал (кабинет мастера на телефоне), бухгалтер — финансы.
  var PRESETS = [
    { id: 'manager', title: 'Управляющий', perms: ['inbox', 'crm', 'booking', 'booking_setup', 'orders', 'catalog', 'analytics', 'finance', 'activity', 'team'] },
    { id: 'admin', title: 'Администратор', perms: ['inbox', 'crm', 'booking', 'booking_setup', 'orders', 'catalog', 'analytics'] },
    { id: 'master', title: 'Мастер', perms: ['booking_own'] },
    { id: 'accountant', title: 'Бухгалтер', perms: ['finance', 'analytics'] },
    { id: 'sales', title: 'Менеджер', perms: ['inbox', 'crm', 'orders', 'catalog'] },
    { id: 'seller', title: 'Продавец', perms: ['inbox', 'orders', 'catalog'] },
    { id: 'kitchen', title: 'Кухня', perms: ['orders'] },
    { id: 'courier', title: 'Курьер', perms: ['orders'] },
    { id: 'operator', title: 'Оператор чатов', perms: ['inbox'] }
  ];
  var COLORS = ['#2a5ce8', '#0d9488', '#7c3aed', '#db2777', '#ea580c', '#0891b2', '#4f46e5', '#16a34a'];

  function icon(n, cls) { return window.VF ? VF.icon(n, cls) : ''; }
  function esc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  function tok() { try { return localStorage.getItem('auth_token'); } catch (e) { return null; } }
  function toast(msg, type, extra) { if (window.VF) VF.toast(msg, Object.assign({ type: type || 'info' }, extra || {})); else alert(msg); }

  function call(method, path, body) {
    var h = { Authorization: 'Bearer ' + tok() };
    if (body) h['Content-Type'] = 'application/json';
    return fetch('/api/team' + path, { method: method, headers: h, body: body ? JSON.stringify(body) : undefined })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; });
      })
      .catch(function () { return { ok: false, status: 0, data: { message: 'Нет связи с сервером' } }; });
  }
  function errOf(res) {
    var d = res && res.data || {};
    var x = d.detail || d.message;
    if (x && typeof x === 'object') return { code: x.error, text: x.message || x.error || 'Ошибка' };
    return { code: null, text: x || 'Не удалось выполнить' };
  }
  function som(v) { return (Number(v) || 0).toLocaleString('ru-RU', { maximumFractionDigits: 2 }) + ' сом'; }
  function initials(name) {
    var p = String(name || '?').trim().split(/\s+/);
    return ((p[0] || '?')[0] + (p[1] ? p[1][0] : '')).toUpperCase();
  }
  function fmtPhone(p) {
    var d = String(p || '').replace(/\D/g, '');
    if (d.length === 12 && d.indexOf('996') === 0) return '+996 ' + d.slice(3, 6) + ' ' + d.slice(6, 9) + ' ' + d.slice(9);
    return p || '';
  }
  function colorOf(s) { var h = 0; s = String(s || ''); for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0; return COLORS[h % COLORS.length]; }
  function fmtDay(iso) {
    if (!iso) return '';
    return new Intl.DateTimeFormat('ru-RU', { timeZone: 'Asia/Bishkek', day: 'numeric', month: 'short' }).format(new Date(iso)).replace('.', '');
  }
  function ago(iso) {
    if (!iso) return '';
    var s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 90) return 'только что';
    if (s < 3600) return Math.round(s / 60) + ' мин назад';
    if (s < 86400) return Math.round(s / 3600) + ' ч назад';
    if (s < 86400 * 2) return 'вчера';
    return fmtDay(iso);
  }
  function permTitle(key) {
    var p = (st.data && st.data.permissions || []).filter(function (x) { return x.key === key; })[0];
    return p ? p.title : key;
  }

  // ── загрузка и отрисовка ──────────────────────────────────────────────
  function load() {
    return call('GET', '').then(function (res) {
      if (window.VF && VF.ready) VF.ready();
      if (!res.ok) {
        var e = errOf(res);
        root.innerHTML = '<div class="tm-empty"><div class="ic-big">' + icon('lock') + '</div><h3>Раздел недоступен</h3><p>' + esc(e.text) + '</p></div>';
        return;
      }
      st.data = res.data;
      draw();
    });
  }

  function draw() {
    var d = st.data;
    if (!d.plan_ok) {
      root.innerHTML = '<div class="tm-empty"><div class="ic-big">' + icon('users') + '</div>' +
        '<h3>Сотрудники — на тарифах Старт, Profi и Voksy Beauty</h3>' +
        '<p>Администратор, менеджер или мастер получают свой вход и работают с чатами, клиентами и записями. Вы решаете, какие разделы им открыть.</p>' +
        '<a class="btn btn-primary" href="/static/dashboard.html#plans">Выбрать тариф</a></div>';
      return;
    }
    var members = d.members || [];
    var active = members.filter(function (m) { return m.is_active; }).length;
    var inc = !!d.included;                      // Voksy Beauty: места входят в тариф
    var full = inc && d.limit && active >= d.limit;
    var monthly = d.free ? 'бесплатно' : inc ? 'в тарифе' : som(d.monthly_som);
    var low = !d.free && !inc && d.wallet_som < (d.monthly_som || 0);
    var addTitle = inc && d.limit ? 'В тарифе ' + d.plan_name + ' — до ' + d.limit + ' ' + staffWord(d.limit) : 'Можно добавить до ' + d.max_members + ' сотрудников';
    var third = inc
      ? '<div class="tm-stat"><div class="k">Тариф</div><div class="v tm-plan">' + esc(d.plan_name || '') + (d.plan_until ? ' <small>до ' + esc(fmtDay(d.plan_until)) + '</small>' : '') + '</div></div>'
      : '<div class="tm-stat' + (low ? ' warn' : '') + '"><div class="k">На кошельке</div><div class="v">' + esc(d.free ? '—' : som(d.wallet_som)) + '</div></div>';
    if (d.limited) { drawLimited(); return; }
    var html = '<section class="tm-hero">' +
      '<div class="tm-hero-ic">' + icon('users') + '</div>' +
      '<div class="tm-hero-main"><h2>Ваша команда</h2><p>У каждого сотрудника свой вход по email и паролю и только те разделы, которые вы открыли. ' +
      'Деньги, тариф, настройки бота и каналы видите только вы.</p></div>' +
      '<div class="tm-hero-btns"><button type="button" class="btn" id="tm-roles">' + icon('star') + '<span>Роли' + ((d.roles || []).length ? ' · ' + d.roles.length : '') + '</span></button>' +
      '<button type="button" class="btn btn-primary" id="tm-add"' + (d.can_add ? '' : ' disabled title="' + esc(addTitle) + '"') + '>' +
      icon('user-plus') + '<span>Добавить сотрудника</span></button></div>' +
      '<div class="tm-stats">' +
      '<div class="tm-stat' + (full ? ' warn' : '') + '"><div class="k">Сотрудники</div><div class="v">' + active +
        (inc && !d.limit ? ' <small>без лимита</small>' : ' <small>из ' + (inc ? d.limit : d.max_members) + '</small>') + '</div></div>' +
      '<div class="tm-stat"><div class="k">В месяц</div><div class="v">' + esc(monthly) + '</div></div>' +
      third +
      '</div></section>';
    if (full) {
      html += '<div class="tm-upsell">' + icon('sparkles') + '<div><b>Все места тарифа заняты: ' + active + ' из ' + d.limit + '.</b> ' +
        'Нужен ещё сотрудник — перейдите на тариф больше, места добавятся сразу после оплаты.</div>' +
        '<a class="btn btn-sm btn-primary" href="/static/dashboard.html#plans">Сменить тариф</a></div>';
    }
    if (!members.length) {
      html += '<div class="tm-empty"><div class="ic-big">' + icon('user-plus') + '</div><h3>Пока вы работаете один</h3>' +
        '<p>Добавьте сотрудника — он войдёт на сайте со своей почтой и паролем и увидит только свои разделы. ' +
        (d.free ? 'Для вашего аккаунта места бесплатные.'
          : inc ? 'Сотрудники входят в тариф ' + esc(d.plan_name) + (d.limit ? ': до ' + d.limit + ' ' + staffWord(d.limit) + ', без доплаты.' : ' без доплаты и лимита.')
          : 'Место стоит ' + d.seat_som + ' сом в месяц, списывается с кошелька.') + '</p>' +
        '<div class="tm-roles-demo"><span>Администратор: всё, кроме денег</span><span>Мастер: свои записи</span><span>Продавец: чаты и каталог</span></div>' +
        '<button type="button" class="btn btn-primary" id="tm-add2">' + icon('user-plus') + '<span>Добавить сотрудника</span></button></div>';
    } else {
      html += '<div class="tm-list">' + members.map(memberCard).join('') + '</div>';
      html += noLoginMasters();
      html += '<div class="tm-note"><b>Как сотрудник войдёт:</b> откройте ему ' + esc(location.host) + ' → «Войти», email и пароль из окна доступа. ' +
        'Ответы сотрудника клиентам подписаны его именем в чатах. ' +
        (d.free ? '' : inc ? 'Места входят в тариф: пока тариф оплачен, сотрудники работают без доплаты. Закончится тариф — доступ сотрудников приостановится до продления, вам придёт сообщение.'
          : 'Место продлевается само раз в ' + d.seat_days + ' дней (' + d.seat_som + ' сом); не хватит денег на кошельке — доступ сотрудника приостановится, вам придёт сообщение.') + '</div>';
    }
    root.innerHTML = html;
    var add = document.getElementById('tm-add'), add2 = document.getElementById('tm-add2');
    var rb = document.getElementById('tm-roles');
    if (rb) rb.addEventListener('click', rolesManager);
    bindToggles();
    if (add) add.addEventListener('click', function () { editor(null); });
    if (add2) add2.addEventListener('click', function () { editor(null); });
    Array.prototype.forEach.call(root.querySelectorAll('[data-give-login]'), function (b) {
      b.addEventListener('click', function () { editor(null, { master_id: b.getAttribute('data-give-login') }); });
    });
    Array.prototype.forEach.call(root.querySelectorAll('[data-more]'), function (b) {
      b.addEventListener('click', function () { moreMenu(b, find(b.getAttribute('data-more'))); });
    });
    Array.prototype.forEach.call(root.querySelectorAll('[data-on]'), function (b) {
      b.addEventListener('click', function () { activate(find(b.getAttribute('data-on')), b); });
    });
    Array.prototype.forEach.call(root.querySelectorAll('[data-edit]'), function (b) {
      b.addEventListener('click', function () { editor(find(b.getAttribute('data-edit'))); });
    });
    Array.prototype.forEach.call(root.querySelectorAll('[data-pick-master]'), function (b) {
      b.addEventListener('click', function () { pickMaster(find(b.getAttribute('data-pick-master'))); });
    });
  }

  function find(id) { return (st.data.members || []).filter(function (m) { return m.id === id; })[0]; }
  function roleOf(id) { return (st.data.roles || []).filter(function (r) { return r.id === id; })[0]; }

  // Выбор разделов: «Свой журнал (мастер)» — отдельная роль. Отметили его — остальные снимаются, отметили
  // другой раздел — снимается он. Возвращает текст подсказки, если что-то сняли.
  function togglePerm(chosen, k) {
    var on = !chosen[k], note = '';
    if (on && k === MASTER) {
      if (Object.keys(chosen).some(function (x) { return chosen[x] && x !== MASTER; })) note = 'Мастер видит только свой журнал — другие разделы сняты';
      Object.keys(chosen).forEach(function (x) { chosen[x] = false; });
    } else if (on && chosen[MASTER]) {
      chosen[MASTER] = false;
      note = '«Свой журнал (мастер)» снят: мастер не совмещается с другими разделами';
    }
    chosen[k] = on;
    return note;
  }
  function permGrid(perms, chosen) {
    return '<div class="tm-pgrid">' + perms.map(function (p) {
      return '<label class="tm-pcard' + (chosen[p.key] ? ' on' : '') + (p.key === MASTER ? ' master' : '') + '" data-perm="' + p.key + '">' +
        '<input type="checkbox"' + (chosen[p.key] ? ' checked' : '') + '><span class="box">' + icon('check') + '</span>' +
        '<span><span class="t">' + icon(PERM_ICONS[p.key] || 'check') + esc(p.title) + '</span><span class="d">' + esc(p.hint) + '</span></span></label>';
    }).join('') + '</div>' +
      '<div class="tm-master-note" hidden>' + icon('user-round') + '<span><b>Роль «Мастер»:</b> видит только свои записи, график команды и свою статистику, меняет только свой профиль. ' +
      'Журнал салона, клиенты, касса и настройки ему закрыты.</span></div>';
  }
  function syncGrid(el, chosen) {
    Array.prototype.forEach.call(el.querySelectorAll('.tm-pcard'), function (c) {
      var on = !!chosen[c.getAttribute('data-perm')];
      c.classList.toggle('on', on);
      c.querySelector('input').checked = on;
    });
    var n = el.querySelector('.tm-master-note');
    if (n) n.hidden = !chosen[MASTER];
  }

  // Мастер журнала, чьи записи видит этот вход (один вход — один мастер). «Свой журнал» без мастера —
  // сотрудник войдёт и увидит «вход не привязан»: показываем это прямо в карточке с кнопкой «Выбрать».
  // Мастера журнала, у которых нет своего входа: «Сотрудники» и «Записи → Мастера» теперь сходятся
  function noLoginMasters() {
    var d = st.data;
    if (!d.booking_on) return '';
    var list = (d.masters || []).filter(function (x) { return x.is_active && !x.team_member_id; });
    if (!list.length) return '';
    return '<div class="tm-nologin"><div class="tm-nologin-h">' + icon('calendar') + '<div><b>Мастера в журнале без своего входа</b>' +
      '<span>Они не видят свои записи на телефоне и не получают уведомления о новых записях.</span></div></div>' +
      list.map(function (x) {
        return '<div class="tm-nologin-r"><span class="tm-ava sm" style="background:' + esc(x.color || colorOf(x.name)) + '">' + esc(initials(x.name)) + '</span>' +
          '<b>' + esc(x.name) + '</b><button type="button" class="btn btn-sm" data-give-login="' + esc(x.id) + '"' + (d.can_add ? '' : ' disabled') + '>' +
          icon('key-round') + '<span>Дать вход</span></button></div>';
      }).join('') + '</div>';
  }

  function masterLine(m) {
    if (!st.data.booking_on) return '';
    var own = (m.permissions || []).indexOf('booking_own') >= 0;
    if (m.master) {
      return '<div class="tm-master">' + icon('calendar') + '<span>Мастер в журнале: <b>' + esc(m.master.name) + '</b>' +
        (m.master.is_active ? '' : ' · карточка выключена') + '</span>' +
        (st.data.limited ? '' : '<button type="button" class="btn btn-ghost btn-sm" data-pick-master="' + esc(m.id) + '">Сменить</button>') + '</div>';
    }
    if (!own) return '';
    return '<div class="tm-master warn">' + icon('triangle-alert') + '<span><b>Не привязан к мастеру.</b> Войдёт, но не увидит записи — ' +
      (st.data.limited ? 'попросите владельца выбрать, кто он в журнале.' : 'выберите, кто он в журнале.') + '</span>' +
      (st.data.limited ? '' : '<button type="button" class="btn btn-primary btn-sm" data-pick-master="' + esc(m.id) + '">Выбрать мастера</button>') + '</div>';
  }

  function masterOptions(m) {
    var list = st.data.masters || [];
    return '<option value="">' + (list.length ? '— не мастер —' : 'Мастеров ещё нет — добавьте в «Записи → Мастера»') + '</option>' +
      list.map(function (x) {
        var busy = x.team_member_id && (!m || x.team_member_id !== m.id) ? find(x.team_member_id) : null;
        return '<option value="' + esc(x.id) + '"' + (m && m.master && m.master.id === x.id ? ' selected' : '') + '>' +
          esc(x.name) + (x.is_active ? '' : ' (выключен)') + (busy ? ' — сейчас вход: ' + esc(busy.name) : '') + '</option>';
      }).join('');
  }

  function pickMaster(m) {
    if (!m) return;
    var dlg = dialog(
      '<div class="vf-dialog-head"><div><h3>Кто ' + esc(m.name) + ' в журнале?</h3>' +
      '<div class="muted" style="font-size:13px;margin-top:4px">Сотрудник увидит записи и график этого мастера. Один вход — один мастер.</div></div>' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="Закрыть">' + icon('x') + '</button></div>' +
      '<div class="vf-dialog-body"><div class="field"><label class="label" for="tm-pm">Мастер</label>' +
      '<select class="select-native" id="tm-pm">' + masterOptions(m) + '</select></div>' +
      '<div id="tm-pm-err" class="hint" style="color:var(--vf-danger)" hidden></div></div>' +
      '<div class="vf-dialog-foot"><button type="button" class="btn" data-close>Отмена</button>' +
      '<button type="button" class="btn btn-primary" id="tm-pm-save">Сохранить</button></div>', 'vf-dialog-sm');
    dlg.el.querySelector('#tm-pm-save').addEventListener('click', function () {
      var b = this;
      b.disabled = true;
      call('PATCH', '/' + m.id, { master_id: dlg.el.querySelector('#tm-pm').value || '' }).then(function (res) {
        b.disabled = false;
        if (!res.ok) { var e = dlg.el.querySelector('#tm-pm-err'); e.textContent = errOf(res).text; e.hidden = false; return; }
        dlg.close();
        if (res.data.team) st.data = res.data.team; else replaceMember(res.data.member);
        draw();
        toast(res.data.member && res.data.member.master ? 'Готово: ' + res.data.member.name + ' видит журнал мастера ' + res.data.member.master.name : 'Вход отвязан от мастера', 'success');
      });
    });
  }

  function memberCard(m) {
    var reason = { unpaid: 'не оплачено', plan: 'закончился тариф', limit: 'сверх лимита тарифа', owner: 'вручную' }[m.status_reason] || 'вручную';
    var status = !m.is_active ? '<span class="tm-pill off">Выключен · ' + esc(reason) + '</span>'
      : m.online ? '<span class="tm-pill on">В сети</span>'
      : '<span class="tm-pill idle">' + (m.last_login_at ? 'Последний вход ' + esc(ago(m.last_seen_at || m.last_login_at)) : 'Ещё не входили') + '</span>';
    var meta = [];
    if (st.data.included) { if (m.is_active) meta.push('Входит в тариф'); }
    else if (m.paid_until) meta.push((m.is_active ? 'Оплачено до ' : 'Было оплачено до ') + esc(fmtDay(m.paid_until)));
    else if (st.data.free) meta.push('Место бесплатное');
    if (m.created_at) meta.push('Добавлен ' + esc(fmtDay(m.created_at)));
    return '<div class="tm-card' + (m.is_active ? '' : ' off') + '">' +
      '<div class="tm-ava" style="background:' + colorOf(m.email) + '">' + esc(initials(m.name)) + (m.online ? '<span class="dot"></span>' : '') + '</div>' +
      '<div class="tm-main">' +
      '<div class="tm-name">' + esc(m.name) + (m.role_title ? '<span class="tm-role">· ' + esc(m.role_title) + '</span>' : '') +
      (m.role_id && roleOf(m.role_id) ? '<span class="tm-pill role">' + icon('star') + 'роль</span>' : '') + status + '</div>' +
      '<div class="tm-sub"><span>' + icon('mail') + esc(m.email) + '</span>' + (m.phone ? '<span>' + icon('phone') + esc(fmtPhone(m.phone)) + '</span>' : '') + '</div>' +
      '<div class="tm-perms">' + (m.permissions || []).map(function (k) {
        return '<span class="tm-perm">' + icon(PERM_ICONS[k] || 'check') + esc(permTitle(k)) + '</span>';
      }).join('') + '</div>' +
      masterLine(m) +
      (meta.length ? '<div class="tm-meta">' + meta.map(function (x) { return '<span>' + x + '</span>'; }).join('') + '</div>' : '') +
      '</div>' +
      '<div class="tm-actions">' +
      accessSwitch(m) +
      (m.is_active && !st.data.limited ? '<button type="button" class="btn btn-sm" data-edit="' + esc(m.id) + '">' + icon('pencil') + '<span class="vf-desktop-only">Изменить</span></button>' : '') +
      '<button type="button" class="btn btn-ghost btn-icon" data-more="' + esc(m.id) + '" aria-label="Ещё">' + icon('ellipsis') + '</button>' +
      '</div></div>';
  }

  function moreMenu(btn, m) {
    if (!m || !window.VF) return;
    var items = st.data.limited ? [{ label: 'Новый пароль', icon: 'key-round', onClick: function () { newPassword(m); } }] : [
      { label: 'Изменить разделы и данные', icon: 'pencil', onClick: function () { editor(m); } },
      { label: 'Новый пароль', icon: 'key-round', onClick: function () { newPassword(m); } }
    ];
    if (m.is_active) items.push({ label: 'Выключить доступ', icon: 'power', onClick: function () { deactivate(m); } });
    else items.push({ label: 'Включить доступ', icon: 'power', onClick: function () { activate(m); } });
    if (!st.data.limited) {
      items.push({ sep: true });
      items.push({ label: 'Удалить сотрудника', icon: 'trash-2', danger: true, onClick: function () { remove(m); } });
    }
    VF.menu(btn, items);
  }

  // Переключатель «Вход» прямо на карточке: выключить доступ сотруднику — одно нажатие (и подтверждение)
  function accessSwitch(m) {
    return '<label class="tm-switch" title="' + (m.is_active ? 'Вход включён — нажмите, чтобы выключить' : 'Вход выключен — нажмите, чтобы включить') + '">' +
      '<input type="checkbox" data-toggle="' + esc(m.id) + '"' + (m.is_active ? ' checked' : '') + '><span class="tr"></span>' +
      '<span class="lb">' + (m.is_active ? 'Вход вкл.' : 'Вход выкл.') + '</span></label>';
  }
  function bindToggles() {
    Array.prototype.forEach.call(root.querySelectorAll('[data-toggle]'), function (t) {
      t.addEventListener('change', function () {
        var m = find(t.getAttribute('data-toggle'));
        t.checked = !!(m && m.is_active);          // состояние меняет только ответ сервера
        if (!m) return;
        if (m.is_active) deactivate(m); else activate(m);
      });
    });
  }

  // Управляющий (раздел «Сотрудники»): только мастера — вход вкл/выкл и новый пароль
  function drawLimited() {
    var d = st.data, members = d.members || [];
    root.innerHTML = '<section class="tm-hero lim"><div class="tm-hero-ic">' + icon('users') + '</div>' +
      '<div class="tm-hero-main"><h2>Мастера салона</h2><p>Здесь можно включить или выключить мастеру вход в его кабинет и поставить новый пароль. ' +
      'Добавить сотрудника и поменять разделы может владелец кабинета.</p></div></section>' +
      (members.length ? '<div class="tm-list">' + members.map(memberCard).join('') + '</div>'
        : '<div class="tm-empty"><div class="ic-big">' + icon('users') + '</div><h3>Мастеров со своим входом пока нет</h3><p>Их добавляет владелец кабинета.</p></div>');
    Array.prototype.forEach.call(root.querySelectorAll('[data-more]'), function (b) {
      b.addEventListener('click', function () { moreMenu(b, find(b.getAttribute('data-more'))); });
    });
    bindToggles();
  }

  // ── свои роли владельца ──
  function rolesManager() {
    var dlg = dialog('<div class="vf-dialog-head"><div><h3>Роли сотрудников</h3><div class="muted" style="font-size:13px;margin-top:4px">' +
      'Своя роль — набор разделов: «Массажист», «Старший администратор». Измените роль — разделы поменяются у всех сотрудников с ней.</div></div>' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="Закрыть">' + icon('x') + '</button></div>' +
      '<div class="vf-dialog-body" id="tm-rl"></div>' +
      '<div class="vf-dialog-foot"><button type="button" class="btn" data-close>Закрыть</button>' +
      '<button type="button" class="btn btn-primary" id="tm-rl-new">' + icon('plus') + '<span>Новая роль</span></button></div>', 'vf-dialog-md');
    function paint() {
      var roles = st.data.roles || [];
      dlg.el.querySelector('#tm-rl').innerHTML = roles.length ? '<div class="tm-rlist">' + roles.map(function (r) {
        return '<div class="tm-rrow"><div class="b"><b>' + icon('star') + esc(r.title) + '</b><span>' + esc(r.permissions.map(permTitle).join(', ')) +
          (r.members ? ' · ' + r.members + ' ' + (r.members === 1 ? 'сотрудник' : 'сотр.') : '') + '</span></div>' +
          '<button type="button" class="btn btn-sm" data-rl-edit="' + esc(r.id) + '">' + icon('pencil') + '<span>Изменить</span></button>' +
          '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-rl-del="' + esc(r.id) + '" aria-label="Удалить">' + icon('trash-2') + '</button></div>';
      }).join('') + '</div>'
        : '<div class="tm-empty sm"><p>Своих ролей пока нет. Готовые («Администратор», «Мастер», «Бухгалтер»…) есть в окне сотрудника — свою роль сделайте, если нужен другой набор разделов.</p></div>';
      Array.prototype.forEach.call(dlg.el.querySelectorAll('[data-rl-edit]'), function (b) {
        b.addEventListener('click', function () { roleEditor(roleOf(b.getAttribute('data-rl-edit')), null, function () { paint(); draw(); }); });
      });
      Array.prototype.forEach.call(dlg.el.querySelectorAll('[data-rl-del]'), function (b) {
        b.addEventListener('click', function () {
          var r = roleOf(b.getAttribute('data-rl-del'));
          if (!r) return;
          VF.confirm({ title: 'Удалить роль «' + r.title + '»?', message: r.members ? 'У сотрудников с этой ролью разделы останутся как есть.' : 'Сотрудников с этой ролью нет.',
            confirmText: 'Удалить', danger: true, icon: 'trash-2' }).then(function (ok) {
            if (!ok) return;
            call('DELETE', '/roles/' + r.id).then(function (res) {
              if (!res.ok) { toast(errOf(res).text, 'error'); return; }
              st.data = res.data.team; paint(); draw();
            });
          });
        });
      });
    }
    dlg.el.querySelector('#tm-rl-new').addEventListener('click', function () { roleEditor(null, null, function () { paint(); draw(); }); });
    paint();
  }

  function roleEditor(r, pre, done) {
    var d = st.data, chosen = {};
    ((r && r.permissions) || (pre && pre.perms) || []).forEach(function (k) { chosen[k] = true; });
    var perms = (d.permissions || []).filter(function (p) { return p.available || chosen[p.key]; });
    var dlg = dialog('<div class="vf-dialog-head"><div><h3>' + (r ? 'Роль «' + esc(r.title) + '»' : 'Новая роль') + '</h3>' +
      '<div class="muted" style="font-size:13px;margin-top:4px">' + (r && r.members ? 'Изменения сразу коснутся ' + r.members + ' сотр. с этой ролью' : 'Название и разделы, которые откроет роль') + '</div></div>' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="Закрыть">' + icon('x') + '</button></div>' +
      '<div class="vf-dialog-body tm-form"><div class="field"><label class="label" for="tm-rt">Название роли</label>' +
      '<input class="input" id="tm-rt" maxlength="80" placeholder="Например: Массажист, Старший администратор" value="' + esc((r && r.title) || (pre && pre.title) || '') + '"></div>' +
      '<div class="label" style="margin:2px 0 8px">Разделы роли</div>' + permGrid(perms, chosen) +
      '<div id="tm-rt-err" class="hint" style="color:var(--vf-danger);font-size:13px;margin-top:10px" hidden></div></div>' +
      '<div class="vf-dialog-foot"><button type="button" class="btn" data-close>Отмена</button>' +
      '<button type="button" class="btn btn-primary" id="tm-rt-save">' + (r ? 'Сохранить' : 'Создать роль') + '</button></div>', 'vf-dialog-lg tm-dlg');
    var el = dlg.el;
    syncGrid(el, chosen);
    Array.prototype.forEach.call(el.querySelectorAll('.tm-pcard'), function (c) {
      c.addEventListener('click', function (e) {
        e.preventDefault();
        var note = togglePerm(chosen, c.getAttribute('data-perm'));
        if (note) toast(note);
        syncGrid(el, chosen);
      });
    });
    el.querySelector('#tm-rt-save').addEventListener('click', function () {
      var b = this, err = el.querySelector('#tm-rt-err');
      var body = { title: el.querySelector('#tm-rt').value.trim(), permissions: Object.keys(chosen).filter(function (k) { return chosen[k]; }) };
      if (!body.title) { err.textContent = 'Назовите роль'; err.hidden = false; return; }
      if (!body.permissions.length) { err.textContent = 'Отметьте хотя бы один раздел'; err.hidden = false; return; }
      b.disabled = true;
      call(r ? 'PATCH' : 'POST', r ? '/roles/' + r.id : '/roles', body).then(function (res) {
        b.disabled = false;
        if (!res.ok) { err.textContent = errOf(res).text; err.hidden = false; return; }
        st.data = res.data.team || st.data;
        dlg.close();
        toast(r ? 'Роль сохранена' + (r.members ? ': разделы обновлены у сотрудников с ней' : '') : 'Роль «' + res.data.role.title + '» создана', 'success');
        if (done) done(res.data.role);
      });
    });
  }

  // ── окно добавления / правки ──────────────────────────────────────────
  function dialog(html, size) {
    var bd = document.createElement('div');
    bd.className = 'vf-backdrop';
    bd.innerHTML = '<div class="vf-dialog ' + (size || '') + '" role="dialog" aria-modal="true">' + html + '</div>';
    document.body.appendChild(bd);
    var m = VF.modal(bd, { onClose: function () { setTimeout(function () { bd.remove(); }, 260); } });
    bd.addEventListener('click', function (e) { if (e.target === bd) m.close('backdrop'); });
    Array.prototype.forEach.call(bd.querySelectorAll('[data-close]'), function (b) { b.addEventListener('click', function () { m.close('cancel'); }); });
    m.open();
    return { el: bd, close: function () { m.close('done'); } };
  }

  function editor(m, pre) {
    var d = st.data;
    var isNew = !m;
    pre = pre || {};
    var perms = (d.permissions || []).filter(function (p) { return p.available || (m && (m.permissions || []).indexOf(p.key) >= 0); });
    var chosen = {};
    (m ? m.permissions : ['inbox', 'crm']).forEach(function (k) { chosen[k] = true; });
    var seenSets = {};
    var selectedRole = m && m.role_id && roleOf(m.role_id) ? m.role_id : null;
    var custom = (d.roles || []).map(function (r) { return { id: 'role:' + r.id, roleId: r.id, title: r.title, perms: r.permissions.slice(), custom: true }; });
    var presets = custom.concat(PRESETS.map(function (p) {
      var ok = p.perms.filter(function (k) { return perms.some(function (x) { return x.key === k; }); });
      // «Кухня» и «Курьер» — один раздел «Заказы», но разные экраны (должность выбирает экран) — обе роли видны
      var sig = ok.slice().sort().join() + (p.id === 'kitchen' || p.id === 'courier' ? ':' + p.id : '');
      // без нужных разделов роль не показываем; одинаковые наборы (Управляющий без «Финансов») — один раз
      if (!ok.length || seenSets[sig] || (p.id === 'accountant' && ok.indexOf('finance') < 0)) return null;
      seenSets[sig] = true;
      return Object.assign({}, p, { perms: ok });
    }).filter(Boolean));
    var activeNow = (d.members || []).filter(function (x) { return x.is_active; }).length;
    var cost = !isNew || d.free ? ''
      : d.included
        ? '<div class="tm-cost ok">' + icon('check') + '<span>Входит в тариф <b>' + esc(d.plan_name) + '</b>' +
          (d.limit ? ': будет ' + (activeNow + 1) + ' из ' + d.limit + ' ' + staffWord(d.limit) : '') + '. Без доплаты.</span></div>'
        : '<div class="tm-cost">' + icon('wallet') + '<span>Сейчас с кошелька спишется <b>' + d.seat_som + ' сом</b>, дальше — раз в ' + d.seat_days +
          ' дней. На кошельке ' + esc(som(d.wallet_som)) + '. Выключить сотрудника можно в любой момент.</span></div>';
    var dlg = dialog(
      '<div class="vf-dialog-head"><div><h3>' + (isNew ? 'Новый сотрудник' : 'Сотрудник: ' + esc(m.name)) + '</h3>' +
      '<div class="muted" style="font-size:13px;margin-top:4px">' + (isNew ? 'Свой вход по email и паролю, только выбранные разделы' : 'Изменения доступа действуют сразу') + '</div></div>' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="Закрыть">' + icon('x') + '</button></div>' +
      '<form class="vf-dialog-body tm-form" id="tm-form" autocomplete="off">' +
      '<div class="grid2">' +
      '<div class="field"><label class="label" for="tm-name">Имя</label><input class="input" id="tm-name" maxlength="120" required placeholder="Асель" value="' + esc(m ? m.name : '') + '"></div>' +
      '<div class="field"><label class="label" for="tm-role">Должность</label><input class="input" id="tm-role" maxlength="80" list="tm-roles" placeholder="Администратор" value="' + esc(m ? m.role_title || '' : '') + '">' +
      '<datalist id="tm-roles">' + PRESETS.map(function (p) { return '<option value="' + esc(p.title) + '">'; }).join('') + '</datalist></div>' +
      '<div class="field"><label class="label" for="tm-email">Email — логин для входа</label><input class="input" id="tm-email" type="email" maxlength="255" required placeholder="asel@gmail.com" value="' + esc(m ? m.email : '') + '"></div>' +
      '<div class="field"><label class="label" for="tm-phone">Телефон <span class="muted">(необязательно)</span></label><input class="input" id="tm-phone" type="tel" maxlength="40" placeholder="+996 700 123 456" value="' + esc(m ? m.phone || '' : '') + '">' +
      '<div class="hint">Чтобы отправить доступ в WhatsApp одним нажатием</div></div>' +
      '</div>' +
      (isNew ? '<div class="field"><label class="label" for="tm-pw">Пароль</label><div class="tm-pw"><input class="input" id="tm-pw" maxlength="64" placeholder="Придумаем сами, если оставить пустым">' +
        '<button type="button" class="btn" id="tm-gen">' + icon('refresh-cw') + '<span>Придумать</span></button></div>' +
        '<div class="hint">Не короче 6 символов. Пароль покажем один раз после добавления.</div>' +
        '<label class="tm-check"><input type="checkbox" id="tm-mail" checked><span>Отправить вход сотруднику на почту</span></label></div>'
        : '<div class="field"><label class="label">Пароль</label><div><button type="button" class="btn btn-sm" id="tm-newpw">' + icon('key-round') + '<span>Задать новый пароль</span></button></div></div>') +
      (d.booking_on ? '<div class="field" id="tm-master-f"><label class="label" for="tm-master">Мастер в журнале записи</label>' +
        '<select class="select-native" id="tm-master">' + masterOptions(m) + '</select>' +
        '<div class="hint">Для роли «Мастер»: сотрудник увидит записи и график этого мастера. Администратору — «не мастер».</div></div>' : '') +
      '<div class="label" style="margin:2px 0 8px">Что откроем сотруднику</div>' +
      (presets.length ? '<div class="tm-presets">' + presets.map(function (p) {
        return '<button type="button" class="tm-preset' + (p.custom ? ' custom' : '') + '" data-preset="' + esc(p.id) + '">' + (p.custom ? icon('star') : '') + esc(p.title) + '</button>';
      }).join('') + '</div>' : '') +
      permGrid(perms, chosen) +
      '<div class="hint" style="margin:10px 0 14px">Всегда закрыто: кошелёк и оплата, тариф, настройки бота и каналов, телефония, другие сотрудники.</div>' +
      cost +
      '<div id="tm-err" class="hint" style="color:var(--vf-danger);font-size:13px;margin-top:10px" hidden></div>' +
      '</form>' +
      '<div class="vf-dialog-foot"><button type="button" class="btn btn-ghost tm-saverole" id="tm-saverole">' + icon('star') + '<span>Сохранить как роль</span></button>' +
      '<button type="button" class="btn" data-close>Отмена</button>' +
      '<button type="button" class="btn btn-primary" id="tm-save">' + (isNew ? (d.free || d.included ? 'Добавить' : 'Добавить за ' + d.seat_som + ' сом') : 'Сохранить') + '</button></div>',
      'vf-dialog-lg tm-dlg');
    var el = dlg.el;
    function sig() { return Object.keys(chosen).filter(function (k) { return chosen[k]; }).sort().join(); }
    function sync() {
      syncGrid(el, chosen);
      var r = selectedRole && roleOf(selectedRole);
      if (r && r.permissions.slice().sort().join() !== sig()) selectedRole = null;   // разделы поменяли — уже не «по роли»
      Array.prototype.forEach.call(el.querySelectorAll('.tm-preset'), function (b) {
        var p = presets.filter(function (x) { return x.id === b.getAttribute('data-preset'); })[0];
        var on = p && (selectedRole ? p.roleId === selectedRole : !p.custom && p.perms.slice().sort().join() === sig());
        // «Кухня» и «Курьер» с одним набором разделов — горит та, что в должности
        var rt = ((el.querySelector('#tm-role') || {}).value || '').trim();
        if (on && (p.id === 'kitchen' || p.id === 'courier') && (rt === 'Кухня' || rt === 'Курьер')) on = rt === p.title;
        b.classList.toggle('on', !!on);
      });
    }
    var touched = false;            // владелец сам трогал разделы — выбор мастера их не перезаписывает
    Array.prototype.forEach.call(el.querySelectorAll('.tm-pcard'), function (c) {
      c.addEventListener('click', function (e) {
        e.preventDefault();
        touched = true;
        var note = togglePerm(chosen, c.getAttribute('data-perm'));
        if (note) toast(note);
        sync();
      });
    });
    Array.prototype.forEach.call(el.querySelectorAll('.tm-preset'), function (b) {
      b.addEventListener('click', function () {
        var p = presets.filter(function (x) { return x.id === b.getAttribute('data-preset'); })[0];
        if (!p) return;
        touched = true;
        chosen = {};
        p.perms.forEach(function (k) { chosen[k] = true; });
        selectedRole = p.roleId || null;
        var role = el.querySelector('#tm-role');
        if (role && (!role.value.trim() || p.custom || presets.some(function (x) { return x.title === role.value.trim(); }))) role.value = p.title;
        sync();
      });
    });
    sync();
    var gen = el.querySelector('#tm-gen');
    if (gen) gen.addEventListener('click', function () { el.querySelector('#tm-pw').value = genPassword(); });
    var npw = el.querySelector('#tm-newpw');
    if (npw) npw.addEventListener('click', function () { dlg.close(); newPassword(m); });
    var msel = el.querySelector('#tm-master');
    if (msel) msel.addEventListener('change', function () {
      // выбрали мастера: пустое или служебное имя («Мастер 2») — берём имя мастера, роль — «Мастер»
      var x = (d.masters || []).filter(function (r) { return r.id === msel.value; })[0];
      var nm = el.querySelector('#tm-name');
      if (x && (!nm.value.trim() || /^\s*(мастер|сотрудник|массажист)\s*\d*\s*$/i.test(nm.value))) nm.value = x.name;
      // выбрали мастера: пока разделы не трогали (или ничего не отмечено) — роль «Мастер»
      var none = !Object.keys(chosen).some(function (k) { return chosen[k]; });
      if (x && ((isNew && !touched) || none)) { chosen = { booking_own: true }; selectedRole = null; sync(); }
      var role = el.querySelector('#tm-role');
      if (x && role && !role.value.trim()) role.value = 'Мастер';
    });
    if (pre.master_id && el.querySelector('#tm-master')) {     // «Дать вход» мастеру из списка без входа
      el.querySelector('#tm-master').value = pre.master_id;
      el.querySelector('#tm-master').dispatchEvent(new Event('change'));
      setTimeout(function () { var em = el.querySelector('#tm-email'); if (em) em.focus(); }, 80);
    }
    el.querySelector('#tm-saverole').addEventListener('click', function () {
      var permsOut = Object.keys(chosen).filter(function (k) { return chosen[k]; });
      if (!permsOut.length) { showErr('Отметьте разделы, которые войдут в роль'); return; }
      roleEditor(null, { title: el.querySelector('#tm-role').value.trim(), perms: permsOut }, function (r) {
        presets.unshift({ id: 'role:' + r.id, roleId: r.id, title: r.title, perms: r.permissions.slice(), custom: true });
        var box = el.querySelector('.tm-presets');
        if (box) box.insertAdjacentHTML('afterbegin', '<button type="button" class="tm-preset custom" data-preset="role:' + esc(r.id) + '">' + icon('star') + esc(r.title) + '</button>');
        var nb = el.querySelector('[data-preset="role:' + r.id + '"]');
        if (nb) nb.addEventListener('click', function () { chosen = {}; r.permissions.forEach(function (k) { chosen[k] = true; }); selectedRole = r.id; el.querySelector('#tm-role').value = r.title; sync(); });
        chosen = {}; r.permissions.forEach(function (k) { chosen[k] = true; });
        selectedRole = r.id;
        el.querySelector('#tm-role').value = r.title;
        sync();
      });
    });
    var form = el.querySelector('#tm-form');
    form.addEventListener('submit', function (e) { e.preventDefault(); save(); });
    el.querySelector('#tm-save').addEventListener('click', save);

    function showErr(t) { var x = el.querySelector('#tm-err'); x.textContent = t || ''; x.hidden = !t; }
    function save() {
      var permsOut = Object.keys(chosen).filter(function (k) { return chosen[k]; });
      var body = {
        name: el.querySelector('#tm-name').value.trim(),
        role_title: el.querySelector('#tm-role').value.trim(),
        email: el.querySelector('#tm-email').value.trim(),
        phone: el.querySelector('#tm-phone').value.trim(),
        permissions: permsOut
      };
      if (!body.name) { showErr('Укажите имя сотрудника'); el.querySelector('#tm-name').focus(); return; }
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(body.email)) { showErr('Проверьте email — по нему сотрудник будет входить'); el.querySelector('#tm-email').focus(); return; }
      if (!permsOut.length) { showErr('Отметьте хотя бы один раздел'); return; }
      if (msel) {
        body.master_id = msel.value || '';
        if (chosen.booking_own && !body.master_id && (d.masters || []).length) {
          showErr('Выберите мастера в журнале — без него «Свой журнал» пустой'); msel.focus(); return;
        }
      }
      if (selectedRole) body.role_id = selectedRole;
      else if (m && m.role_id) body.role_id = '';
      if (isNew) {
        var pw = el.querySelector('#tm-pw').value.trim();
        if (pw && pw.length < 6) { showErr('Пароль — не короче 6 символов'); el.querySelector('#tm-pw').focus(); return; }
        if (pw) body.password = pw;
        body.send_email = !!(el.querySelector('#tm-mail') || {}).checked;
      }
      var btn = el.querySelector('#tm-save');
      btn.disabled = true;
      showErr('');
      call(isNew ? 'POST' : 'PATCH', isNew ? '' : '/' + m.id, body).then(function (res) {
        btn.disabled = false;
        if (!res.ok) {
          var er = errOf(res);
          showErr(er.text);
          if (er.code === 'wallet_low') walletLow(er.text);
          if (er.code === 'plan_limit') planLimit(er.text);
          return;
        }
        dlg.close();
        if (res.data.team) st.data = res.data.team; else replaceMember(res.data.member);
        if (window.VoksiAISidebar && window.VoksiAISidebar.refreshWallet) window.VoksiAISidebar.refreshWallet();
        draw();
        if (isNew) credentials(res.data.member, res.data.password, true, res.data.email);
        else toast('Сохранено: доступ сотрудника обновлён', 'success');
      });
    }
  }

  function replaceMember(m) {
    if (!m) return;
    var list = st.data.members || [];
    for (var i = 0; i < list.length; i++) if (list[i].id === m.id) list[i] = m;
  }

  // после «до» и «из»: до 21 сотрудника, до 3 сотрудников (родительный падеж)
  function staffWord(n) {
    n = Math.abs(n);
    return (n % 10 === 1 && n % 100 !== 11) ? 'сотрудника' : 'сотрудников';
  }

  function planLimit(text) {
    toast(text, 'error', {
      action: function () { location.href = '/static/dashboard.html#plans'; },
      actionLabel: 'Сменить тариф', duration: 10000
    });
  }

  function walletLow(text) {
    toast(text, 'error', {
      action: function () { if (window.VoksiAISidebar && window.VoksiAISidebar.openTopup) window.VoksiAISidebar.openTopup(); },
      actionLabel: 'Пополнить', duration: 9000
    });
  }

  // ── доступ: показать пароль один раз, скопировать, отправить в WhatsApp ──
  function credentials(m, password, created, mail) {
    var site = location.origin;
    var text = 'Здравствуйте, ' + m.name + '! Ваш вход в кабинет Voksy AI:\n' +
      site + ' → «Войти»\nEmail: ' + m.email + '\nПароль: ' + password + '\nПароль можно сменить после входа (меню → «Сменить пароль»).';
    var wa = '';
    var digits = String(m.phone || '').replace(/\D/g, '');
    if (digits.length === 10 && digits[0] === '0') digits = '996' + digits.slice(1);
    if (digits.length >= 11) wa = 'https://wa.me/' + digits + '?text=' + encodeURIComponent(text);
    var dlg = dialog(
      '<div class="vf-dialog-head"><div class="row" style="gap:14px;align-items:center"><span class="tm-done-ic">' + icon('circle-check') + '</span>' +
      '<div><h3>' + (created ? esc(m.name) + ' — в команде' : 'Новый пароль для ' + esc(m.name)) + '</h3>' +
      '<div class="muted" style="font-size:13px;margin-top:3px">Пароль показываем один раз — отправьте его сотруднику</div></div></div></div>' +
      '<div class="vf-dialog-body">' +
      '<div class="tm-creds">' +
      '<div class="tm-cred"><span class="k">Сайт</span><span class="v">' + esc(location.host) + ' → «Войти»</span></div>' +
      '<div class="tm-cred"><span class="k">Email</span><span class="v">' + esc(m.email) + '</span><button type="button" class="btn btn-ghost btn-icon btn-sm" data-copy="' + esc(m.email) + '" aria-label="Скопировать email">' + icon('copy') + '</button></div>' +
      '<div class="tm-cred"><span class="k">Пароль</span><span class="v mono">' + esc(password) + '</span><button type="button" class="btn btn-ghost btn-icon btn-sm" data-copy="' + esc(password) + '" aria-label="Скопировать пароль">' + icon('copy') + '</button></div>' +
      '</div>' +
      (mail ? '<div class="tm-mailres ' + (mail.sent ? 'ok' : 'err') + '">' + icon(mail.sent ? 'circle-check' : 'circle-alert') +
        '<span>' + (mail.sent ? 'Письмо со входом отправлено на ' + esc(m.email) + '. Если его нет — пусть проверит «Спам».' : esc(mail.message || 'Письмо не ушло')) + '</span></div>' : '') +
      (created ? '<div class="tm-note">Сотрудник увидит только: ' + esc((m.permissions || []).map(permTitle).join(', ')) + '. Его ответы клиентам будут подписаны именем «' + esc(m.name) + '».</div>' : '') +
      '</div>' +
      '<div class="vf-dialog-foot" style="flex-wrap:wrap">' +
      '<button type="button" class="btn" id="tm-copy-all">' + icon('copy') + '<span>Скопировать всё</span></button>' +
      (mail && mail.sent ? '' : '<button type="button" class="btn" id="tm-send-mail">' + icon('mail') + '<span>Отправить на почту</span></button>') +
      (wa ? '<a class="btn tm-wa" href="' + esc(wa) + '" target="_blank" rel="noopener">' + icon('message-circle') + '<span>Отправить в WhatsApp</span></a>' : '') +
      '<button type="button" class="btn btn-primary" data-close>Готово</button></div>', 'vf-dialog-sm');
    function copy(t) {
      var done = function () { toast('Скопировано', 'success'); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(t).then(done, function () { fallbackCopy(t); done(); });
      else { fallbackCopy(t); done(); }
    }
    Array.prototype.forEach.call(dlg.el.querySelectorAll('[data-copy]'), function (b) { b.addEventListener('click', function () { copy(b.getAttribute('data-copy')); }); });
    dlg.el.querySelector('#tm-copy-all').addEventListener('click', function () { copy(text); });
    var sm = dlg.el.querySelector('#tm-send-mail');
    if (sm) sm.addEventListener('click', function () {
      sm.disabled = true;
      call('POST', '/' + m.id + '/send-access', { password: password }).then(function (res) {
        if (!res.ok) { sm.disabled = false; toast(errOf(res).text, 'error'); return; }
        sm.querySelector('span').textContent = 'Отправлено';
        toast('Письмо со входом отправлено на ' + m.email, 'success');
      });
    });
  }
  function fallbackCopy(t) {
    var ta = document.createElement('textarea'); ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch (e) { /* ignore */ }
    ta.remove();
  }

  // ── действия ──────────────────────────────────────────────────────────
  function newPassword(m) {
    var dlg = dialog(
      '<div class="vf-dialog-head"><div><h3>Новый пароль для ' + esc(m.name) + '</h3>' +
      '<div class="muted" style="font-size:13px;margin-top:4px">Старый перестанет подходить: сотрудник выйдет на всех устройствах и войдёт с новым.</div></div>' +
      '<button type="button" class="btn btn-ghost btn-icon btn-sm" data-close aria-label="Закрыть">' + icon('x') + '</button></div>' +
      '<div class="vf-dialog-body"><div class="field"><label class="label" for="tm-np">Пароль</label>' +
      '<div class="tm-pw"><input class="input" id="tm-np" maxlength="64" autocomplete="new-password" placeholder="Придумаем сами, если оставить пустым">' +
      '<button type="button" class="btn" id="tm-np-gen">' + icon('refresh-cw') + '<span>Придумать</span></button></div>' +
      '<div class="hint">Не короче 6 символов.</div></div>' +
      '<label class="tm-check"><input type="checkbox" id="tm-np-mail" checked><span>Отправить сотруднику на почту ' + esc(m.email) + '</span></label>' +
      '<div id="tm-np-err" class="hint" style="color:var(--vf-danger);font-size:13px" hidden></div></div>' +
      '<div class="vf-dialog-foot"><button type="button" class="btn" data-close>Отмена</button>' +
      '<button type="button" class="btn btn-primary" id="tm-np-save">' + icon('key-round') + '<span>Сменить пароль</span></button></div>', 'vf-dialog-sm');
    var el = dlg.el;
    el.querySelector('#tm-np-gen').addEventListener('click', function () { el.querySelector('#tm-np').value = genPassword(); });
    el.querySelector('#tm-np-save').addEventListener('click', function () {
      var b = this, pw = el.querySelector('#tm-np').value.trim(), err = el.querySelector('#tm-np-err');
      if (pw && pw.length < 6) { err.textContent = 'Пароль — не короче 6 символов'; err.hidden = false; return; }
      b.disabled = true;
      var body = { send_email: el.querySelector('#tm-np-mail').checked };
      if (pw) body.password = pw;
      call('POST', '/' + m.id + '/password', body).then(function (res) {
        b.disabled = false;
        if (!res.ok) { err.textContent = errOf(res).text; err.hidden = false; return; }
        dlg.close();
        var keep = find(m.id);
        var nm = Object.assign({}, res.data.member, { master: keep ? keep.master : null });
        replaceMember(nm);
        draw();
        credentials(nm, res.data.password, false, res.data.email);
      });
    });
  }

  function genPassword() {
    var a = 'abcdefghjkmnpqrstuvwxyz', n = '23456789', s = '';
    var rnd = function (max) { var u = new Uint32Array(1); (window.crypto || window.msCrypto).getRandomValues(u); return u[0] % max; };
    for (var i = 0; i < 4; i++) s += a[rnd(a.length)];
    s += '-';
    for (var j = 0; j < 4; j++) s += n[rnd(n.length)];
    return s;
  }

  function deactivate(m) {
    var offMsg = st.data.included
      ? 'Сотрудник сразу выйдет из кабинета, а его место в тарифе освободится — можно отдать другому. Включить снова можно в любой момент, если есть свободное место.'
      : 'Сотрудник сразу выйдет из кабинета. Оплаченный срок сохранится — включить снова можно без доплаты до ' + (m.paid_until ? fmtDay(m.paid_until) : 'конца срока') + '.';
    VF.confirm({ title: 'Выключить доступ для ' + m.name + '?', message: offMsg,
      confirmText: 'Выключить', danger: true, icon: 'power' }).then(function (ok) {
      if (!ok) return;
      call('POST', '/' + m.id + '/deactivate').then(function (res) {
        if (!res.ok) { toast(errOf(res).text, 'error'); return; }
        st.data = res.data.team || st.data;
        draw();
        toast(m.name + ': доступ выключен', 'success');
      });
    });
  }

  function activate(m, btn) {
    if (!m) return;
    var paid = m.paid_until && new Date(m.paid_until).getTime() > Date.now();
    var go = function () {
      if (btn) btn.disabled = true;
      call('POST', '/' + m.id + '/activate').then(function (res) {
        if (btn) btn.disabled = false;
        if (!res.ok) {
          var e = errOf(res);
          if (e.code === 'wallet_low') walletLow(e.text); else if (e.code === 'plan_limit') planLimit(e.text); else toast(e.text, 'error');
          return;
        }
        st.data = res.data.team || st.data;
        if (window.VoksiAISidebar && window.VoksiAISidebar.refreshWallet) window.VoksiAISidebar.refreshWallet();
        draw();
        toast(m.name + ': доступ включён', 'success');
      });
    };
    if (paid || st.data.free || st.data.included) { go(); return; }
    VF.confirm({ title: 'Включить ' + m.name + '?', message: 'С кошелька спишется ' + st.data.seat_som + ' сом за следующие ' + st.data.seat_days + ' дней.',
      confirmText: 'Включить за ' + st.data.seat_som + ' сом', icon: 'wallet' }).then(function (ok) { if (ok) go(); });
  }

  function remove(m) {
    VF.confirm({ title: 'Удалить ' + m.name + '?', message: 'Сотрудник больше не сможет войти.' + (st.data.included || st.data.free ? '' : ' Оплаченные дни не возвращаются.') + ' Переписка и клиенты, с которыми он работал, остаются у вас.',
      confirmText: 'Удалить', danger: true }).then(function (ok) {
      if (!ok) return;
      call('DELETE', '/' + m.id).then(function (res) {
        if (!res.ok) { toast(errOf(res).text, 'error'); return; }
        st.data = res.data.team || st.data;
        draw();
        toast('Удалено из команды: ' + m.name, 'success');
      });
    });
  }

  function start() {
    root = document.getElementById('tm-root');
    if (!root) return;
    if (!tok()) { location.href = '/static/login.html'; return; }
    load();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
