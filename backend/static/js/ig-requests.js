/* ============================================================================
 * js/ig-requests.js — Instagram: авто-принятие «Запросов на переписку»
 * Общий модуль для «Чат-бота» Старта (start-bot.html → Каналы) и страницы агента
 * Profi (agent.html → Коннекторы).
 *
 *   VoksyIgRequests.mount(container, { agentId: () => id|null })
 *
 * Зачем: новые клиенты Instagram попадают в «Запросы» / «Скрытые запросы», а бот видит
 * только «Основные» и «Общие». Модуль входит в Instagram владельца (логин и пароль, код
 * подтверждения — здесь же) и раз в минуту принимает такие запросы — бот отвечает.
 * Подтверждение в приложении («Это вы? Выберите число»): показываем число с экрана входа
 * (code_kind = approve, code_numbers) и кнопку «Я подтвердил» → POST /approved.
 * Бэкенд — /api/agent/instagram-requests (backend/api/agent_ig_requests.py). IIFE.
 * ========================================================================== */
(function () {
  'use strict';
  var API = '/api/agent/instagram-requests';
  var state = null, loadedAt = 0, mounts = [], loading = null, stateAgent = null;

  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  function ic(n) { return (window.VF && VF.icon) ? VF.icon(n) : ''; }
  function toast(msg, type) { if (window.VF && VF.toast) VF.toast(msg, { type: type || 'info' }); else alert(msg); }
  function agentId() {
    for (var i = 0; i < mounts.length; i++) { var f = mounts[i].opts.agentId; var v = f && f(); if (v) return v; }
    return null;
  }
  function url(path) {
    var u = API + (path || ''), id = agentId();
    return id ? u + (u.indexOf('?') < 0 ? '?' : '&') + 'agent_id=' + encodeURIComponent(id) : u;
  }
  function errOf(d) {
    var m = d && (d.detail != null ? d.detail : d.message);
    if (m && typeof m === 'object') m = m.message || m.detail || JSON.stringify(m);
    return m || 'Не получилось, попробуйте ещё раз';
  }
  function api(path, method, body) {
    var tok = ''; try { tok = localStorage.getItem('auth_token') || ''; } catch (e) { /* ignore */ }
    return fetch(url(path), {
      method: method || 'GET',
      headers: Object.assign({ Authorization: 'Bearer ' + tok }, body ? { 'Content-Type': 'application/json' } : {}),
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; });
    }).catch(function () { return { ok: false, status: 0, data: { detail: 'Нет связи с сервером' } }; });
  }
  function ago(iso) {
    if (!iso) return '';
    var s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 90) return 'только что';
    if (s < 3600) return Math.round(s / 60) + ' мин назад';
    if (s < 86400) return Math.round(s / 3600) + ' ч назад';
    return new Date(iso).toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' });
  }

  function load(force) {
    if (agentId() !== stateAgent) { force = true; state = null; }
    if (!force && state && Date.now() - loadedAt < 5000) { drawAll(); return Promise.resolve(state); }
    if (loading) return loading;
    var forAgent = agentId();
    loading = api('').then(function (r) {
      loading = null;
      stateAgent = forAgent;
      state = r.ok ? r.data : null; loadedAt = Date.now();
      drawAll();
      return state;
    });
    return loading;
  }

  // ---------------------------------------------------------------- стили
  function css() {
    if (document.getElementById('igr-css')) return;
    var st = document.createElement('style'); st.id = 'igr-css';
    st.textContent =
      '.igr-row{display:flex;align-items:center;gap:12px;padding:12px 0;border-bottom:1px solid var(--vf-border,#e2e8f0)}' +
      '.igr-logo{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;flex:0 0 auto;background:#fde7f0;color:#c1356b}' +
      '.igr-logo svg{width:20px;height:20px}' +
      '.igr-info{flex:1;min-width:0}.igr-info b{font-size:14px}.igr-sub{font-size:12.5px;color:var(--vf-text-muted,#64748b);margin-top:2px}' +
      '.igr-sub.ok{color:var(--vf-success,#15803d)}.igr-sub.warn{color:var(--vf-warning,#b45309)}' +
      '.igr-act{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}' +
      '.igr-field{margin:14px 0}.igr-field label.l{display:block;font-weight:600;font-size:13px;margin-bottom:6px}' +
      '.igr-hint{font-size:12px;color:var(--vf-text-muted,#64748b);margin-top:4px}' +
      '.igr-steps{margin:0;padding-left:20px;font-size:13.5px;line-height:1.55}' +
      '.igr-sw{display:flex;align-items:flex-start;justify-content:space-between;gap:14px;padding:10px 0;border-bottom:1px solid var(--vf-border,#e2e8f0)}' +
      '.igr-sw .t b{font-size:14px}.igr-sw .t div{font-size:12.5px;color:var(--vf-text-muted,#64748b);margin-top:2px}' +
      '.igr-wait{display:flex;flex-direction:column;align-items:center;gap:10px;text-align:center;padding:12px 0}' +
      '.igr-big{color:var(--vf-success,#15803d)}.igr-big svg{width:44px;height:44px}' +
      '.igr-code{font-size:22px;letter-spacing:6px;text-align:center;max-width:220px;margin:0 auto;display:block}' +
      '.igr-list{margin:6px 0 0;padding:0;list-style:none;font-size:13px}.igr-list li{padding:4px 0;border-bottom:1px dashed var(--vf-border,#e2e8f0)}' +
      '.igr-nums{display:flex;justify-content:center;gap:12px;flex-wrap:wrap;margin:4px 0 14px}' +
      '.igr-num{min-width:84px;padding:10px 16px;border-radius:16px;border:2px solid var(--vf-primary,#2a5ce8);color:var(--vf-primary,#2a5ce8);font-size:40px;font-weight:700;line-height:1.1;text-align:center;font-variant-numeric:tabular-nums}' +
      '.igr-nums.many .igr-num{min-width:64px;font-size:30px}' +
      '.igr-more{margin-top:14px;font-size:13px}.igr-more summary{cursor:pointer;color:var(--vf-text-muted,#64748b)}' +
      '@media (max-width:760px){.igr-row{flex-wrap:wrap}.igr-act{width:100%;justify-content:flex-start}}';
    document.head.appendChild(st);
  }

  // ---------------------------------------------------------------- строка канала
  function rowHtml(s) {
    var st = s.status, sub, cls = '', act = '';
    var logo = '<span class="igr-logo">' + ic('inbox') + '</span>';
    if (st === 'active') {
      sub = '@' + esc(s.username || '') + ' · запросы принимаются сами, раз в минуту';
      if (s.approved_total) sub += ' · принято: ' + Number(s.approved_total) + (s.last_approved_at ? ' (последний ' + ago(s.last_approved_at) + ')' : '');
      cls = 'ok';
      if (!s.instagram_connected) { sub += '<br>⚠ Instagram в каналах не подключён — бот не ответит. Подключите Instagram выше'; cls = 'warn'; }
      else if (s.last_error) { sub += '<br>⚠ ' + esc(s.last_error); cls = 'warn'; }
      act = '<button class="btn btn-sm" type="button" data-igr="settings">' + ic('settings') + ' Настройки</button>';
    } else if (st === 'logging_in' || st === 'need_code') {
      sub = st !== 'need_code' ? 'Входим в Instagram…' : (s.code_kind === 'approve'
        ? 'Подтвердите вход в приложении Instagram' + ((s.code_numbers || []).length === 1 ? ': число ' + esc(s.code_numbers[0]) : '')
        : 'Instagram ждёт код подтверждения'); cls = 'warn';
      act = '<button class="btn btn-sm btn-primary" type="button" data-igr="continue">Продолжить</button>';
    } else if (st === 'relogin' || st === 'error') {
      sub = (st === 'relogin' ? 'Instagram завершил вход — новые клиенты из «Запросов» снова без ответа' : 'Вход не удался') +
        (s.last_error ? ': ' + esc(s.last_error) : ''); cls = 'warn';
      act = '<button class="btn btn-sm btn-primary" type="button" data-igr="connect">' + (st === 'relogin' ? 'Войти заново' : 'Включить') + '</button>' +
        (st === 'relogin' ? '<button class="btn btn-sm btn-ghost" type="button" data-igr="off">Отключить</button>' : '');
    } else {
      sub = 'Новые клиенты пишут в «Запросы» и «Скрытые запросы» — бот их не видит. Включите, и бот будет отвечать им сразу';
      act = '<button class="btn btn-sm btn-primary" type="button" data-igr="connect">Включить</button>';
    }
    return logo + '<div class="igr-info"><b>Новые клиенты из «Запросов»</b><div class="igr-sub ' + cls + '">' + sub + '</div></div>' +
      '<div class="igr-act">' + act + '</div>';
  }

  function drawAll() {
    mounts = mounts.filter(function (m) { return m.el && document.body.contains(m.el); });
    mounts.forEach(function (m) {
      if (!state || !state.available) { m.el.innerHTML = ''; m.el.style.display = 'none'; return; }
      m.el.style.display = '';
      m.el.className = 'igr-row';
      m.el.innerHTML = rowHtml(state);
      bind(m.el);
    });
  }

  function bind(el) {
    el.querySelectorAll('[data-igr]').forEach(function (b) {
      var a = b.getAttribute('data-igr');
      b.addEventListener('click', function () {
        if (a === 'connect') openConnect(); else if (a === 'continue') showProgress();
        else if (a === 'settings') openSettings(); else if (a === 'off') disconnect();
      });
    });
  }

  // ---------------------------------------------------------------- окно
  function dialog(title, body, foot, onClose) {
    var back = document.createElement('div');
    back.className = 'vf-backdrop';
    back.innerHTML = '<div class="vf-dialog vf-dialog-sm" role="dialog" aria-modal="true">' +
      '<div class="vf-dialog-head"><h3>' + esc(title) + '</h3><button class="btn btn-ghost btn-icon btn-sm" type="button" data-close aria-label="Закрыть">' + ic('x') + '</button></div>' +
      '<div class="vf-dialog-body"></div>' + (foot ? '<div class="vf-dialog-foot">' + foot + '</div>' : '') + '</div>';
    back.querySelector('.vf-dialog-body').innerHTML = body;
    document.body.appendChild(back);
    var m;
    function cleanup() { setTimeout(function () { back.remove(); }, 260); if (onClose) onClose(); }
    if (window.VF && VF.modal) {
      m = VF.modal(back, { onClose: cleanup });
      m.open();
    } else {
      back.style.display = 'flex'; back.classList.add('open');
      back.querySelectorAll('[data-close]').forEach(function (x) { x.addEventListener('click', function () { m.close(); }); });
      m = { close: function () { back.remove(); if (onClose) onClose(); } };
    }
    function onKey(e) { if (e.key === 'Escape') { document.removeEventListener('keydown', onKey); m.close(); } }
    document.addEventListener('keydown', onKey);
    return { el: back, body: back.querySelector('.vf-dialog-body'), close: function () { document.removeEventListener('keydown', onKey); m.close(); } };
  }

  var timer = null;
  function stopPoll() { if (timer) { clearInterval(timer); timer = null; } }

  function openConnect() {
    var s = state || {};
    var d = dialog('Новые клиенты из «Запросов»',
      '<p style="margin-top:0">Кто пишет вам в Instagram впервые, попадает в <b>«Запросы»</b> или <b>«Скрытые запросы»</b>, и бот их не видит. Мы войдём в ваш Instagram и раз в минуту будем принимать такие запросы — бот сразу ответит, как остальным.</p>' +
      '<div class="igr-field"><label class="l" for="igr-u">Аккаунт Instagram</label><input class="input" id="igr-u" autocomplete="username" placeholder="например, salon_bishkek" value="' + esc(s.username || '') + '">' +
      '<div class="igr-hint">Тот же аккаунт, что подключён в «Каналах» → Instagram.</div></div>' +
      '<div class="igr-field"><label class="l" for="igr-p">Пароль Instagram</label><input class="input" id="igr-p" type="password" autocomplete="current-password">' +
      '<div class="igr-hint">Пароль нужен один раз для входа и не сохраняется. Если Instagram пришлёт код — введёте его здесь.</div></div>' +
      '<div class="note note-warning" style="margin-top:14px"><b>Важно:</b> вход неофициальный (как приложение Instagram на ещё одном телефоне). Instagram может попросить подтвердить вход в приложении и выбрать число — это число мы покажем здесь. Если Instagram завершит вход, пришлём сообщение в Telegram-бот.</div>',
      '<button class="btn" type="button" data-close>Отмена</button><button class="btn btn-primary" type="button" id="igr-go">Войти и включить</button>');
    var go = d.el.querySelector('#igr-go');
    function submit() {
      var u = d.el.querySelector('#igr-u').value.trim(), p = d.el.querySelector('#igr-p').value;
      if (!u) { toast('Укажите аккаунт Instagram', 'error'); return; }
      if (!p) { toast('Введите пароль Instagram', 'error'); return; }
      go.disabled = true;
      api('/login', 'POST', { username: u, password: p }).then(function (r) {
        go.disabled = false;
        if (!r.ok) { toast(errOf(r.data), 'error'); return; }
        state = r.data; loadedAt = Date.now(); drawAll();
        d.close(); showProgress();
      });
    }
    go.addEventListener('click', submit);
    d.el.querySelector('#igr-p').addEventListener('keydown', function (e) { if (e.key === 'Enter') submit(); });
    setTimeout(function () { var f = d.el.querySelector(s.username ? '#igr-p' : '#igr-u'); if (f) f.focus(); }, 60);
  }

  function showProgress() {
    var shownKind = null;
    var d = dialog('Вход в Instagram', '<div id="igr-box"></div>',
      '<button class="btn" type="button" data-close>Закрыть</button>', function () { stopPoll(); load(true); });
    function paint(s) {
      var box = d.el.querySelector('#igr-box'); if (!box || !s) return;
      if (s.status === 'need_code' && s.code_kind === 'approve') {
        var key = 'approve:' + (s.code_numbers || []).join(',') + '|' + (s.code_hint || '');
        if (shownKind === key) return;   // не перерисовывать, пока владелец в приложении
        shownKind = key;
        paintApprove(box, s);
        return;
      }
      if (s.status === 'need_code') {
        if (shownKind === 'code:' + (s.code_hint || '')) return;   // не перерисовывать поле, пока вводят код
        shownKind = 'code:' + (s.code_hint || '');
        box.innerHTML = '<p style="margin-top:0">' + esc(s.code_hint || 'Введите код подтверждения от Instagram.') + '</p>' +
          '<input class="input igr-code" id="igr-c" inputmode="numeric" autocomplete="one-time-code" maxlength="8" placeholder="123456">' +
          '<div style="text-align:center;margin-top:12px"><button class="btn btn-primary" type="button" id="igr-send">Подтвердить</button></div>' +
          '<div class="igr-hint" style="text-align:center">Код не пришёл за пару минут — закройте окно и нажмите «Включить» ещё раз.</div>';
        var inp = box.querySelector('#igr-c'), btn = box.querySelector('#igr-send');
        function send() {
          var v = inp.value.replace(/\D/g, '');
          if (v.length < 4) { toast('Введите код из цифр', 'error'); return; }
          btn.disabled = true;
          api('/code', 'POST', { code: v }).then(function (r) {
            btn.disabled = false;
            if (!r.ok) { toast(errOf(r.data), 'error'); return; }
            state = r.data; shownKind = null; paint(state); drawAll();
          });
        }
        btn.addEventListener('click', send);
        inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') send(); });
        setTimeout(function () { inp.focus(); }, 60);
        return;
      }
      shownKind = s.status;
      if (s.status === 'active') {
        stopPoll();
        box.innerHTML = '<div class="igr-wait"><div class="igr-big">' + ic('circle-check') + '</div><b style="font-size:16px">Готово, вход выполнен</b>' +
          '<div class="igr-hint" style="max-width:340px">Раз в минуту принимаем новые «Запросы» в @' + esc(s.username || '') + ', и бот отвечает. Проверьте: напишите в Direct с аккаунта, который не подписан на вас.</div>' +
          (s.instagram_connected ? '' : '<div class="note note-warning" style="margin-top:8px">Instagram в «Каналах» не подключён — без него бот не ответит. Подключите Instagram в строке выше.</div>') + '</div>';
        return;
      }
      if (s.status === 'error' || s.status === 'relogin' || s.status === 'off') {
        stopPoll();
        box.innerHTML = '<div class="igr-wait"><b>Не получилось войти</b><div>' + esc(s.last_error || 'Попробуйте ещё раз') + '</div>' +
          '<button class="btn btn-primary btn-sm" type="button" id="igr-again">Попробовать снова</button></div>';
        box.querySelector('#igr-again').addEventListener('click', function () { d.close(); openConnect(); });
        return;
      }
      box.innerHTML = '<div class="igr-wait"><span class="spin" style="width:28px;height:28px;border-color:rgba(100,116,139,.25);border-top-color:var(--vf-primary,#2a5ce8)"></span><b>Входим в Instagram…</b><div class="igr-hint">Обычно 10–30 секунд. Если Instagram попросит подтвердить вход, здесь появится число — его нужно будет выбрать в приложении Instagram.</div></div>';
    }
    // «Это вы? Выберите число»: число с экрана входа, «Я подтвердил», запасной код из цифр
    function paintApprove(box, s) {
      var nums = s.code_numbers || [];
      var head = nums.length ? '<div class="igr-nums' + (nums.length > 1 ? ' many' : '') + '">' +
        nums.map(function (n) { return '<span class="igr-num">' + esc(n) + '</span>'; }).join('') + '</div>' : '';
      var pick = nums.length === 1 ? '<li>Нажмите «Да, это я» и выберите число <b>' + esc(nums[0]) + '</b>.</li>'
        : nums.length ? '<li>Нажмите «Да, это я». Из чисел на телефоне выберите то, которое есть и здесь. Если совпадают два — ничего не выбирайте и нажмите «Начать заново».</li>'
        : '<li>Нажмите «Да, это я».</li>';
      box.innerHTML = head +
        '<p style="margin-top:0"><b>Подтвердите вход в приложении Instagram</b></p>' +
        '<ol class="igr-steps"><li>Откройте Instagram на телефоне — там уведомление о входе («Это вы?»).</li>' + pick +
        '<li>Вернитесь сюда и нажмите «Я подтвердил».</li></ol>' +
        (nums.length ? '' : '<div class="note note-warning" style="margin-top:12px">Если Instagram просит выбрать число, а здесь его нет — не выбирайте наугад: неверное число отклоняет вход. Закройте уведомление и нажмите «Начать заново».</div>') +
        '<div style="text-align:center;margin-top:14px"><button class="btn btn-primary" type="button" id="igr-ok">Я подтвердил</button></div>' +
        '<details class="igr-more"><summary>Instagram прислал код из цифр (почта, SMS, WhatsApp)?</summary>' +
        '<input class="input igr-code" id="igr-c" inputmode="numeric" autocomplete="one-time-code" maxlength="8" placeholder="123456" style="margin-top:10px">' +
        '<div style="text-align:center;margin-top:8px"><button class="btn btn-sm" type="button" id="igr-send">Отправить код</button></div></details>' +
        '<div class="igr-hint" style="text-align:center;margin-top:12px">Не пришло уведомление или число не совпало — <a href="#" id="igr-restart">начать заново</a>. Мы войдём с того же устройства, Instagram покажет новое число.</div>';
      var ok = box.querySelector('#igr-ok');
      ok.addEventListener('click', function () {
        ok.disabled = true;
        api('/approved', 'POST').then(function (r) {
          ok.disabled = false;
          if (!r.ok) { toast(errOf(r.data), 'error'); return; }
          state = r.data; shownKind = null; paint(state); drawAll();
        });
      });
      var inp = box.querySelector('#igr-c'), btn = box.querySelector('#igr-send');
      function send() {
        var v = inp.value.replace(/\D/g, '');
        if (v.length < 4) { toast('Введите код из цифр', 'error'); return; }
        btn.disabled = true;
        api('/code', 'POST', { code: v }).then(function (r) {
          btn.disabled = false;
          if (!r.ok) { toast(errOf(r.data), 'error'); return; }
          state = r.data; shownKind = null; paint(state); drawAll();
        });
      }
      btn.addEventListener('click', send);
      inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') send(); });
      box.querySelector('#igr-restart').addEventListener('click', function (e) { e.preventDefault(); d.close(); openConnect(); });
    }
    paint(state);
    stopPoll();
    timer = setInterval(function () {
      api('').then(function (r) { if (r.ok) { state = r.data; loadedAt = Date.now(); paint(state); drawAll(); } });
    }, 2000);
  }

  function openSettings() {
    var s = state || {};
    var list = (s.last_approved || []).slice(0, 8).map(function (r) {
      return '<li>@' + esc(r.username || '—') + ' · ' + (r.folder === 'hidden' ? 'из «Скрытых»' : 'из «Запросов»') + ' · ' + ago(r.at) + '</li>';
    }).join('');
    var d = dialog('Новые клиенты из «Запросов»',
      '<div class="igr-sw" style="padding-top:0"><div class="t"><b>Принимать «Запросы»</b><div>Пишут впервые и не подписаны на вас.</div></div>' +
      '<label class="switch"><input type="checkbox" id="igr-req"' + (s.accept_requests ? ' checked' : '') + '><span class="track"></span></label></div>' +
      '<div class="igr-sw"><div class="t"><b>Принимать «Скрытые запросы»</b><div>Instagram прячет их как возможный спам. Настоящий спам бот сам распознает и выйдет из чата.</div></div>' +
      '<label class="switch"><input type="checkbox" id="igr-hid"' + (s.accept_hidden ? ' checked' : '') + '><span class="track"></span></label></div>' +
      '<div class="igr-field"><label class="l">Аккаунт</label>@' + esc(s.username || '') +
      '<div class="igr-hint">Последняя проверка: ' + (s.last_ok_at ? ago(s.last_ok_at) : 'ещё не было') + '. Всего принято: ' + Number(s.approved_total || 0) + '.</div>' +
      (list ? '<ul class="igr-list">' + list + '</ul>' : '') + '</div>' +
      '<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px">' +
      '<button class="btn btn-sm" type="button" id="igr-check">' + ic('refresh-cw') + ' Проверить сейчас</button>' +
      '<button class="btn btn-sm btn-ghost" type="button" id="igr-off" style="color:var(--vf-danger,#b91c1c)">Отключить</button></div>' +
      '<div class="igr-hint">Отключение стирает сохранённый вход. Сам Instagram и бот продолжат работать, но новых клиентов из «Запросов» бот снова не увидит.</div>',
      '<button class="btn" type="button" data-close>Отмена</button><button class="btn btn-primary" type="button" id="igr-save">Сохранить</button>');
    d.el.querySelector('#igr-save').addEventListener('click', function () {
      api('/settings', 'PATCH', { accept_requests: d.el.querySelector('#igr-req').checked, accept_hidden: d.el.querySelector('#igr-hid').checked }).then(function (r) {
        if (!r.ok) { toast(errOf(r.data), 'error'); return; }
        state = r.data; loadedAt = Date.now(); drawAll(); d.close(); toast('Сохранено', 'success');
      });
    });
    d.el.querySelector('#igr-check').addEventListener('click', function () {
      var b = this; b.disabled = true;
      api('/check', 'POST').then(function (r) {
        b.disabled = false;
        if (!r.ok) { toast(errOf(r.data), 'error'); return; }
        state = r.data; loadedAt = Date.now(); drawAll();
        toast('Проверим «Запросы» в течение 15 секунд', 'success');
        setTimeout(function () { load(true); }, 15000);
      });
    });
    d.el.querySelector('#igr-off').addEventListener('click', function () { d.close(); disconnect(); });
  }

  function disconnect() {
    var go = function () {
      api('', 'DELETE').then(function (r) {
        if (!r.ok) { toast(errOf(r.data), 'error'); return; }
        state = r.data; loadedAt = Date.now(); drawAll();
        toast('Отключено: запросы больше не принимаются', 'success');
      });
    };
    if (!(window.VF && VF.confirm)) return go();
    VF.confirm({ title: 'Отключить приём «Запросов»?', message: 'Новые клиенты из «Запросов» Instagram снова останутся без ответа бота. Сохранённый вход будет стёрт.', confirmText: 'Отключить', danger: true })
      .then(function (ok) { if (ok) go(); });
  }

  window.VoksyIgRequests = {
    mount: function (el, opts) {
      if (typeof el === 'string') el = document.querySelector(el);
      if (!el) return;
      css();
      mounts = mounts.filter(function (m) { return m.el !== el && document.body.contains(m.el); });
      mounts.push({ el: el, opts: opts || {} });
      if (state) drawAll();
      load(false);
    },
    reload: function () { return load(true); },
    state: function () { return state; }
  };
})();
