/*
 * «Голос на сайте» — код виджета для сайта клиента (04.12.2026).
 *
 * Посетитель сайта нажимает кнопку и говорит с голосом агента: тот же /static/widget.js, что у
 * «Голосовых ассистентов» (вкладка «Встраивание»), с сокетом /ws/eleven/<карточка голоса агента>.
 * На сервере (handler_eleven._apply_agent_knowledge) карточка агента получает те же знания, прайс,
 * мастеров и запись, что на звонке; минуты — из кошелька владельца, диалоги — в «Диалогах».
 *
 * Общий модуль для Profi (agent.html → настройки → «Голос на сайте») и Старта (start-bot.html →
 * раздел «Голос на сайте»). Глобально только window.VoksySiteWidget.
 *   VoksySiteWidget.mount(el, {assistantId, missingText})
 *   VoksySiteWidget.code(assistantId, position)  — текст кода (для тестов)
 */
(function () {
  'use strict';

  var POSITIONS = [['bottom-right', 'Справа внизу'], ['bottom-left', 'Слева внизу']];
  var POS_KEY = 'vf_site_widget_pos';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function ic(name) { return window.VF && window.VF.icon ? window.VF.icon(name, 'ic-sm') : ''; }
  function origin() { return window.location.origin || 'https://voksyai.online'; }

  function code(assistantId, position) {
    var o = origin();
    return '<!-- Voksy AI: голосовой агент на сайте -->\n' +
      '<script src="' + o + '/static/widget.js"\n' +
      '        data-assistantId="' + assistantId + '"\n' +
      '        data-server="' + o + '"\n' +
      '        data-ws-path="/ws/eleven/"\n' +
      '        data-position="' + (position || 'bottom-right') + '"\n' +
      '        async></' + 'script>';
  }

  function toast(text) {
    if (window.VF && window.VF.toast) { window.VF.toast(text, { type: 'success' }); return; }
    if (typeof window.showToast === 'function') { window.showToast(text, 'success'); return; }
  }

  function copy(text, done) {
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); } catch (e) { /* ничего */ }
      ta.remove();
      done();
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  }

  function savedPos() {
    try { var v = localStorage.getItem(POS_KEY); return v === 'bottom-left' ? v : 'bottom-right'; } catch (e) { return 'bottom-right'; }
  }

  function injectStyle() {
    if (document.getElementById('vsw-style')) return;
    var st = document.createElement('style');
    st.id = 'vsw-style';
    st.textContent =
      '.vsw{display:flex;flex-direction:column;gap:14px}' +
      '.vsw-lead{margin:0;color:var(--vf-text-2,#475569);line-height:1.55;font-size:14px}' +
      '.vsw-points{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px;margin:0;padding:0;list-style:none}' +
      '.vsw-points li{display:flex;gap:8px;align-items:flex-start;padding:10px 12px;border:1px solid var(--vf-border,#e2e8f0);' +
        'border-radius:10px;font-size:13px;line-height:1.4;color:var(--vf-text,#0f172a);background:var(--vf-surface,#fff)}' +
      '.vsw-points li .ic{color:var(--vf-accent,#2a5ce8);margin-top:1px}' +
      '.vsw-label{font-size:13px;font-weight:600;color:var(--vf-text,#0f172a);margin-bottom:6px}' +
      '.vsw-seg{display:inline-flex;border:1px solid var(--vf-border,#e2e8f0);border-radius:10px;padding:3px;gap:3px;background:var(--vf-surface-2,#f8fafc)}' +
      '.vsw-seg button{border:0;background:transparent;padding:7px 14px;border-radius:7px;font:inherit;font-size:13px;cursor:pointer;color:var(--vf-text-2,#475569)}' +
      '.vsw-seg button.on{background:var(--vf-surface,#fff);color:var(--vf-text,#0f172a);font-weight:600;box-shadow:0 1px 2px rgba(15,23,42,.08)}' +
      '.vsw-code{position:relative;border:1px solid var(--vf-border,#e2e8f0);border-radius:10px;background:#0f172a;overflow:hidden}' +
      '.vsw-code pre{margin:0;padding:14px 16px;color:#e2e8f0;font:12.5px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;' +
        'white-space:pre;overflow-x:auto}' +
      '.vsw-actions{display:flex;flex-wrap:wrap;gap:8px}' +
      '.vsw-actions .btn{display:inline-flex;align-items:center;gap:6px}' +
      '.vsw-where{margin:0;padding-left:18px;color:var(--vf-text-2,#475569);font-size:13px;line-height:1.7}' +
      '.vsw-where b{color:var(--vf-text,#0f172a);font-weight:600}' +
      '.vsw-note{font-size:12.5px;color:var(--vf-text-3,#64748b);line-height:1.5}' +
      '.vsw-empty{padding:14px 16px;border:1px dashed var(--vf-border,#e2e8f0);border-radius:10px;color:var(--vf-text-2,#475569);font-size:14px;line-height:1.5}' +
      '@media (max-width:760px){.vsw-code pre{font-size:11.5px}.vsw-actions .btn{flex:1 1 auto;justify-content:center}}';
    document.head.appendChild(st);
  }

  function mount(el, opts) {
    if (!el) return;
    opts = opts || {};
    injectStyle();
    var id = String(opts.assistantId || '').trim();
    if (!id) {
      el.innerHTML = '<div class="vsw-empty">' + esc(opts.missingText ||
        'У агента ещё нет голоса. Выберите голос в настройках звонков — и здесь появится код для сайта.') + '</div>';
      return;
    }
    var pos = savedPos();
    el.innerHTML =
      '<div class="vsw">' +
        '<p class="vsw-lead">На вашем сайте появится кнопка. Посетитель нажимает её и говорит с агентом голосом — ' +
          'как по телефону, только без звонка.</p>' +
        '<ul class="vsw-points">' +
          '<li>' + ic('book-open') + '<span>Те же знания, цены и инструкции, что на звонке</span></li>' +
          '<li>' + ic('calendar') + '<span>Подбирает время и записывает, если включена онлайн-запись</span></li>' +
          '<li>' + ic('messages-square') + '<span>Каждый разговор сохраняется в «Диалогах»</span></li>' +
          '<li>' + ic('wallet') + '<span>Минуты списываются с кошелька, как обычный звонок</span></li>' +
        '</ul>' +
        '<div><div class="vsw-label">Где будет кнопка</div><div class="vsw-seg" role="radiogroup">' +
          POSITIONS.map(function (p) {
            return '<button type="button" role="radio" data-pos="' + p[0] + '" class="' + (p[0] === pos ? 'on' : '') + '" aria-checked="' +
              (p[0] === pos) + '">' + esc(p[1]) + '</button>';
          }).join('') +
        '</div></div>' +
        '<div><div class="vsw-label">Код для сайта</div><div class="vsw-code"><pre data-vsw-code></pre></div></div>' +
        '<div class="vsw-actions">' +
          '<button type="button" class="btn btn-primary" data-vsw-copy>' + ic('copy') + '<span>Скопировать код</span></button>' +
          '<a class="btn btn-secondary" target="_blank" rel="noopener" href="/static/eleven-test.html?id=' + encodeURIComponent(id) + '">' +
            ic('play') + '<span>Проверить, как работает</span></a>' +
        '</div>' +
        '<div><div class="vsw-label">Куда вставить</div><ul class="vsw-where">' +
          '<li>Свой сайт — перед закрывающим тегом <b>&lt;/body&gt;</b> на всех страницах.</li>' +
          '<li><b>Tilda</b> — блок «Другое → HTML-код» (T123) на странице или в «Настройки сайта → Вставка кода».</li>' +
          '<li><b>WordPress</b> — в подвал темы или плагином вставки кода в footer.</li>' +
          '<li><b>Wix</b> — «Настройки → Свой код» (Custom Code), место «Body — end».</li>' +
        '</ul></div>' +
        '<div class="vsw-note">Код можно отправить программисту, который ведёт ваш сайт. Голос, язык и инструкции агента ' +
          'меняются здесь, в кабинете — код на сайте менять не нужно. Агент выключен или кошелёк пуст — кнопка на сайте ' +
          'не начнёт разговор.</div>' +
      '</div>';

    var pre = el.querySelector('[data-vsw-code]');
    function draw() { pre.textContent = code(id, pos); }
    draw();
    Array.prototype.forEach.call(el.querySelectorAll('[data-pos]'), function (b) {
      b.addEventListener('click', function () {
        pos = b.getAttribute('data-pos');
        try { localStorage.setItem(POS_KEY, pos); } catch (e) { /* ничего */ }
        Array.prototype.forEach.call(el.querySelectorAll('[data-pos]'), function (x) {
          var on = x === b;
          x.classList.toggle('on', on);
          x.setAttribute('aria-checked', String(on));
        });
        draw();
      });
    });
    var btn = el.querySelector('[data-vsw-copy]');
    btn.addEventListener('click', function () {
      copy(code(id, pos), function () {
        var span = btn.querySelector('span');
        if (span) { span.textContent = 'Скопировано'; setTimeout(function () { span.textContent = 'Скопировать код'; }, 1800); }
        toast('Код скопирован');
      });
    });
  }

  window.VoksySiteWidget = { mount: mount, code: code };
})();
