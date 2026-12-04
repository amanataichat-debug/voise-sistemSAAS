/* ============================================================================
 * agent/instructions-voice.js — Модалки настроек/инструкций агента + выбор голоса, модели оркестратора, телефоны, toggle активности
 * Часть страницы /static/agent.html (Voksy AI Agent).
 * Классический скрипт (НЕ ES-модуль): функции и состояние — глобальные,
 * доступны между всеми файлами agent/*.js и из inline-onclick в разметке.
 * Подключается из agent.html. Документация: backend/static/agent/CLAUDE.md
 * ========================================================================== */

async function loadModels(){
  try{
    const r = await apiFetch(API + '/orchestrator-models');
    if(!r || r.status!==200) return;
    const data = await r.json();
    orchestratorModels = data.models || [];
  }catch(e){}
}

// Номера агента (собственная телефония) — agent/phone.js

// ── TOGGLE ──
async function toggleActive(e){
  const want = e.target.checked;
  try{
    const r = await apiFetch(API + '/', { method:'PUT', body:JSON.stringify({ is_active:want }) });
    if(r && r.status===200){ agentData = await r.json(); renderAgentHeader(); showToast(want?'Агент активирован':'Агент остановлен','success'); }
    else { e.target.checked=!want; showToast('Не удалось изменить статус','error'); }
  }catch(err){ e.target.checked=!want; showToast('Ошибка сети','error'); }
}


// ════════════════ EDIT MODAL ════════════════
function openEditModal(tab){
  fillEditForm();
  switchTab(tab && document.querySelector(`.doc-tab[data-tab="${tab}"]`) ? tab : 'doc_who_am_i');
  document.getElementById('edit-modal-overlay').classList.remove('hidden');
}
function closeEditModal(){ document.getElementById('edit-modal-overlay').classList.add('hidden'); }
function switchTab(tab){
  document.querySelectorAll('.doc-tab').forEach(t => t.classList.toggle('active', t.dataset.tab===tab));
  document.querySelectorAll('.doc-pane').forEach(p => p.classList.toggle('active', p.dataset.pane===tab));
}
function fillEditForm(){
  ['doc_who_am_i','doc_who_we_call','doc_how_we_talk','doc_what_we_offer','doc_rules_and_goals'].forEach(f => { document.getElementById('e-'+f).value = agentData[f]||''; });
}
async function saveEdit(){
  const btn = document.getElementById('edit-save-btn');
  btn.disabled = true; btn.innerHTML = '<div class="spinner" style="width:15px;height:15px;border-width:2px"></div> Сохранение...';
  const body = {
    doc_who_am_i: document.getElementById('e-doc_who_am_i').value,
    doc_who_we_call: document.getElementById('e-doc_who_we_call').value,
    doc_how_we_talk: document.getElementById('e-doc_how_we_talk').value,
    doc_what_we_offer: document.getElementById('e-doc_what_we_offer').value,
    doc_rules_and_goals: document.getElementById('e-doc_rules_and_goals').value,
  };
  try{
    const r = await apiFetch(API + '/', { method:'PUT', body:JSON.stringify(body) });
    if(r && r.status===200){
      agentData = await r.json();
      renderAgentHeader(); renderDocsGrid();
      closeEditModal();
      showToast('Документы сохранены','success');
    } else {
      const err = await r?.json().catch(()=>({}));
      showToast(errText(err.detail ?? err.message),'error');
    }
  }catch(e){ showToast('Ошибка сети','error'); }
  btn.disabled = false; btn.innerHTML = '<i class="fas fa-check"></i> Сохранить';
}

// ════════════════ VOICE SELECTION (shared) ════════════════
const OPENAI_VOICES = ['alloy','echo','marin','cedar','shimmer','ash','ballad','coral','sage','verse'];
const GEMINI_VOICES = ['Zephyr','Puck','Charon','Kore','Fenrir','Leda','Orus','Aoede','Callirrhoe','Autonoe','Enceladus','Iapetus','Umbriel','Algieba','Despina','Erinome','Algenib','Rasalgethi','Laomedeia','Achernar','Alnilam','Schedar','Gacrux','Pulcherrima','Achird','Zubenelgenubi','Vindemiatrix','Sadachbia','Sadaltager','Sulafat'];
// Должен совпадать с YANDEX_VOICES в backend/api/agent.py.
const YANDEX_VOICES = ['marina','dasha','alexander','julia','lera','masha','anton','kirill','filipp','ermil','jane','omazh','zahar','madi_ru','saule_ru'];
const VOICE_DEFAULTS = { gemini:'Kore', openai:'alloy', yandex:'marina', cascade:'Anna' };
// Голоса каскада — VoxTTS realtime (должны совпадать с CASCADE_VOICES в backend/api/agent.py).
const CASCADE_VOICES = ['Anna','Sergey'];
// Режимы синтеза Fish (должны совпадать с FISH_LATENCY_MODES в backend/models/fish_assistant.py).
const FISH_LATENCY_MODES = ['low','balanced','normal'];
const FISH_LATENCY_LABELS = { low:'Быстрый старт', balanced:'Сбалансированный', normal:'Качественный' };

// Пол + краткое описание голоса: [gender('m'|'f'|'n'), описание].
const VOICE_META = {
  gemini: {
    Zephyr:['f','Яркий, живой'], Puck:['m','Бодрый, энергичный'], Charon:['m','Информативный, чёткий'],
    Kore:['f','Уверенный, ровный'], Fenrir:['m','Энергичный, напористый'], Leda:['f','Молодой, лёгкий'],
    Orus:['m','Деловой, собранный'], Aoede:['f','Воздушный, мягкий'], Callirrhoe:['f','Спокойный, расслабленный'],
    Autonoe:['f','Светлый, приветливый'], Enceladus:['m','Мягкий, с придыханием'], Iapetus:['m','Чёткий, ясный'],
    Umbriel:['m','Спокойный, ровный'], Algieba:['m','Ровный, нейтральный'], Despina:['f','Гладкий, плавный'],
    Erinome:['f','Ясный, чистый'], Algenib:['m','Низкий, с хрипотцой'], Rasalgethi:['m','Информативный, внятный'],
    Laomedeia:['f','Позитивный, бодрый'], Achernar:['f','Нежный, мягкий'], Alnilam:['m','Твёрдый, уверенный'],
    Schedar:['m','Ровный, спокойный'], Gacrux:['f','Зрелый, насыщенный'], Pulcherrima:['f','Выразительный, яркий'],
    Achird:['m','Дружелюбный, тёплый'], Zubenelgenubi:['m','Непринуждённый, лёгкий'], Vindemiatrix:['f','Мягкий, деликатный'],
    Sadachbia:['m','Живой, оживлённый'], Sadaltager:['m','Уверенный, знающий'], Sulafat:['f','Тёплый, приятный'],
  },
  openai: {
    alloy:['n','Сбалансированный, нейтральный'], echo:['m','Чёткий, ясный'], marin:['f','Тёплый, приятный'],
    cedar:['m','Глубокий, низкий'], shimmer:['f','Мягкий, светлый'], ash:['m','Спокойный, ровный'],
    ballad:['m','Выразительный, эмоциональный'], coral:['f','Дружелюбный, тёплый'], sage:['f','Спокойный, мягкий'],
    verse:['m','Живой, динамичный'],
  },
  yandex: {
    marina:['f','Тёплый, дружелюбный'], dasha:['f','Живой, современный'], alexander:['m','Уверенный, деловой'],
    julia:['f','Ясный, приветливый'], lera:['f','Мягкий, спокойный'], masha:['f','Лёгкий, молодой'],
    anton:['m','Энергичный, бодрый'], kirill:['m','Ровный, нейтральный'], filipp:['m','Классический, чёткий'],
    ermil:['m','Спокойный, размеренный'], jane:['f','Выразительный, яркий'], omazh:['f','Зрелый, насыщенный'],
    zahar:['m','Низкий, основательный'], madi_ru:['m','Дружелюбный, тёплый'], saule_ru:['f','Мягкий, деликатный'],
  },
  cascade: {
    Anna:['f','Тёплый, дружелюбный'], Sergey:['m','Уверенный, деловой'],
  },
};
const GENDER_INFO = {
  m: { label:'Мужской',     icon:'fa-mars',             cls:'g-m' },
  f: { label:'Женский',     icon:'fa-venus',            cls:'g-f' },
  n: { label:'Нейтральный', icon:'fa-circle-half-stroke', cls:'g-n' },
};
function voiceMeta(type, name){ const m=(VOICE_META[type]||{})[name]; return m ? {gender:m[0], desc:m[1]} : {gender:'n', desc:''}; }
function voicePreviewHtml(type, name){
  const {gender, desc} = voiceMeta(type, name);
  const g = GENDER_INFO[gender] || GENDER_INFO.n;
  return `<span class="voice-ava ${g.cls}"><i class="fas ${g.icon}"></i></span>
    <div class="voice-pv-txt"><b>${esc(name)} · ${g.label} голос</b><span>${esc(desc)}</span></div>`;
}
function updateVoicePreview(sel, descId, type){
  const el = document.getElementById(descId);
  if(el) el.innerHTML = voicePreviewHtml(type, sel.value);
}

// Рендер контрола выбора голоса по типу ассистента.
// ids: { voice, vid, spd, spdv, desc, fvid, flat } — id элементов (модалка и визард используют разные).
function voiceControlHtml(type, cur, ids){
  if(type==='eleven') return elevenVoiceControlHtml(cur, ids);
  if(type==='fish'){
    // У Fish голос — reference_id из библиотеки fish.audio (в т.ч. свой клон),
    // фиксированного списка голосов нет. Модель синтеза не показываем: пока
    // обкатывается только одна (см. FISH_SELECTABLE_MODELS на бэке).
    const spd = (cur.voice_speed!=null) ? cur.voice_speed : 1.0;
    const lat = cur.fish_latency || 'balanced';
    const latOpts = FISH_LATENCY_MODES.map(m =>
      `<option value="${m}" ${m===lat?'selected':''}>${FISH_LATENCY_LABELS[m]||m}</option>`).join('');
    return `<div class="form-group">
        <label class="form-label">Fish Voice ID</label>
        <input type="text" class="form-input" id="${ids.fvid}" value="${esc(cur.fish_voice_id||'')}" placeholder="e58b0d7efca34eb38d5c4985e378abcb">
        <div class="form-hint">ID голоса из <a href="https://fish.audio/" target="_blank">fish.audio</a> (можно свой клон). Пустое поле — голос по умолчанию.</div>
      </div>
      <div class="form-group">
        <label class="form-label">Скорость голоса: <span id="${ids.spdv}">${spd}</span></label>
        <input type="range" id="${ids.spd}" min="0.5" max="1.5" step="0.1" value="${spd}" style="width:100%" oninput="document.getElementById('${ids.spdv}').textContent=this.value">
      </div>
      <div class="form-group">
        <label class="form-label">Режим синтеза</label>
        <select class="form-select" id="${ids.flat}">${latOpts}</select>
        <div class="form-hint">Быстрее — раньше начинает говорить, качественнее — ровнее интонация.</div>
      </div>`;
  }
  if(type==='cartesia'){
    const spd = (cur.voice_speed!=null) ? cur.voice_speed : 1.0;
    return `<div class="form-group">
        <label class="form-label">ID голоса</label>
        <input type="text" class="form-input" id="${ids.vid}" value="${esc(cur.cartesia_voice_id||'')}" placeholder="a0e99841-438c-4a64-b679-ae501e7d6091">
        <div class="form-hint">ID голоса из <a href="https://play.cartesia.ai/" target="_blank">play.cartesia.ai</a></div>
      </div>
      <div class="form-group">
        <label class="form-label">Скорость голоса: <span id="${ids.spdv}">${spd}</span></label>
        <input type="range" id="${ids.spd}" min="0.5" max="1.5" step="0.1" value="${spd}" style="width:100%" oninput="document.getElementById('${ids.spdv}').textContent=this.value">
      </div>`;
  }
  const voices = (type==='gemini') ? GEMINI_VOICES : (type==='yandex') ? YANDEX_VOICES : (type==='cascade') ? CASCADE_VOICES : OPENAI_VOICES;
  const v = cur.voice || VOICE_DEFAULTS[type] || voices[0];
  const opts = voices.map(x=>{
    const g = GENDER_INFO[voiceMeta(type,x).gender] || GENDER_INFO.n;
    return `<option value="${x}" ${x===v?'selected':''}>${x} · ${g.label.toLowerCase()}</option>`;
  }).join('');
  return `<div class="form-group">
      <label class="form-label">Голос</label>
      <select class="form-select" id="${ids.voice}" onchange="updateVoicePreview(this,'${ids.desc}','${type}')">${opts}</select>
      <div class="voice-preview" id="${ids.desc}">${voicePreviewHtml(type, v)}</div>
    </div>`;
}

// Считать выбранный голос в объект для тела запроса.
function readVoiceBody(type, ids){
  if(type==='eleven'){
    const vEl = document.getElementById(ids.voice);
    const opt = vEl && vEl.selectedOptions ? vEl.selectedOptions[0] : null;
    const body = {
      eleven_language: document.getElementById(ids.elang)?.value || null,
      eleven_tts_model: document.getElementById(ids.emodel)?.value || null,
      eleven_stability: parseFloat(document.getElementById(ids.estab)?.value),
    };
    // Движок и голос «речь в речь» шлём, только если их меняли в этом окне. Раньше они уходили при ЛЮБОМ
    // сохранении настроек в том виде, как страница загрузила их при открытии: вкладка, открытая до переключения
    // Gemini → GPT-Live в другой вкладке, молча возвращала старый движок (01.11.2026). Мастер создания
    // (data-initial нет) отправляет всё.
    const engEl = document.getElementById(ids.eng), lvEl = document.getElementById(ids.lvoice);
    const engChanged = !engEl || engEl.dataset.initial === undefined || engEl.value !== engEl.dataset.initial;
    const lvChanged = !lvEl || lvEl.dataset.initial === undefined || lvEl.value.toLowerCase() !== lvEl.dataset.initial.toLowerCase();
    if(engChanged || lvChanged){
      body.eleven_voice_engine = engEl?.value || null;
      body.eleven_live_voice = lvEl?.value || null;
    }
    if(isNaN(body.eleven_stability)) delete body.eleven_stability;
    // Голос отправляем, только когда список загрузился (иначе не затираем текущий)
    if(vEl && !vEl.disabled && vEl.value){ body.eleven_voice_id = vEl.value; body.eleven_voice_name = opt ? (opt.dataset.name || opt.textContent) : null; }
    return body;
  }
  if(type==='fish'){
    const vidEl = document.getElementById(ids.fvid);
    const spdEl = document.getElementById(ids.spd);
    const latEl = document.getElementById(ids.flat);
    return {
      fish_voice_id: vidEl ? (vidEl.value.trim() || null) : null,
      voice_speed: spdEl ? (parseFloat(spdEl.value) || 1.0) : 1.0,
      fish_latency: latEl ? latEl.value : null,
    };
  }
  if(type==='cartesia'){
    const vidEl = document.getElementById(ids.vid);
    const spdEl = document.getElementById(ids.spd);
    return {
      cartesia_voice_id: vidEl ? (vidEl.value.trim() || null) : null,
      voice_speed: spdEl ? (parseFloat(spdEl.value) || 1.0) : 1.0,
    };
  }
  const vEl = document.getElementById(ids.voice);
  return { voice: vEl ? vEl.value : null };
}

const I_VOICE_IDS = { voice:'i-voice', vid:'i-cartesia-voice-id', spd:'i-voice-speed', spdv:'i-voice-speed-val', desc:'i-voice-desc', fvid:'i-fish-voice-id', flat:'i-fish-latency', elang:'i-eleven-lang', emodel:'i-eleven-model', estab:'i-eleven-stab', eng:'i-voice-engine', lvoice:'i-live-voice', ebox:'i-eleven-box', lbox:'i-live-box' };
const W_VOICE_IDS = { voice:'w-voice', vid:'w-cartesia-voice-id', spd:'w-voice-speed', spdv:'w-voice-speed-val', desc:'w-voice-desc', fvid:'w-fish-voice-id', flat:'w-fish-latency', elang:'w-eleven-lang', emodel:'w-eleven-model', estab:'w-eleven-stab', eng:'w-voice-engine', lvoice:'w-live-voice', ebox:'w-eleven-box', lbox:'w-live-box' };

// ════════════════ ELEVENLABS VOICE (единственный голос новых агентов) ════════════════
// Зеркала справочников backend/models/eleven_assistant.py (ELEVEN_TTS_MODELS, ELEVEN_LANGUAGES,
// ELEVEN_STABILITY_LEVELS). Голоса — из аккаунта ElevenLabs: /api/eleven-assistants/voices.
const ELEVEN_TTS_MODELS = [
  { id:'eleven_v3_conversational', title:'Voksy Voice Fast · быстрее, $0.05 / 1000 символов' },
  { id:'eleven_v3', title:'Voksy Voice HD · выразительнее, $0.10 / 1000 символов' },
];
const ELEVEN_LANGUAGES = [
  { code:'ky', title:'Кыргызский' }, { code:'ru', title:'Русский' }, { code:'kk', title:'Казахский' },
  { code:'uz', title:'Узбекский' }, { code:'en', title:'Английский' }, { code:'tr', title:'Турецкий' },
];
const ELEVEN_STABILITY = [
  { v:0, title:'Creative — эмоциональнее' }, { v:0.5, title:'Natural — естественно' }, { v:1, title:'Robust — ровно' },
];
// Движок голоса (eleven_assistant_configs.voice_engine) и голоса GPT-Live — зеркала
// VOICE_ENGINES (backend/models/eleven_assistant.py) и LIVE_VOICES (backend/websockets/live_client.py).
const VOICE_ENGINES = [
  { id:'eleven', title:'Voksy Voice', tags:['Рекомендуем','Кыргызский','Телефония'], hint:'Слышит клиента, думает и отвечает живым голосом. Лучший кыргызский голос.' },
  { id:'gpt_live', title:'Voksy Live', tags:['Речь в речь','Телефония'], hint:'Речь в речь: слушает и говорит одновременно, сам обрабатывает перебивания. Язык ответа модель выбирает по инструкциям и собеседнику.' },
  { id:'gemini_live', title:'Voksy Live Go', tags:['Речь в речь','Телефония'], hint:'Речь в речь: слушает и говорит одновременно, перебивания обрабатывает сам. Кыргызский — на проверке.' },
];
// ElevenLabs — значок звуковой волны (как в кабинете), GPT-Live — логотип OpenAI
function engineLogoHtml(id){
  const VF = window.VF;
  if(!VF) return '';
  return id === 'gpt_live' ? VF.voiceMark('zap', 16)
    : id === 'gemini_live' ? VF.voiceMark('sparkles', 16)
    : `<span class="logo-wrap">${VF.icon('audio-lines')}</span>`;
}
// Цена минуты из кошелька (сом) — /api/eleven-assistants/options, грузится один раз
let voiceEnginePrices = null;
async function loadVoiceEnginePrices(){
  if(voiceEnginePrices) return voiceEnginePrices;
  try{
    const r = await apiFetch('/api/eleven-assistants/options');
    if(r && r.status === 200){
      const o = await r.json();
      voiceEnginePrices = {};
      (o.voice_engines || []).forEach(e => { voiceEnginePrices[e.id] = e.som_per_minute; });
      Object.assign(LIVE_VOICE_LABELS, o.live_voice_labels || {});
      (o.live_voices || []).forEach(v => { if(!LIVE_VOICES.includes(v)) LIVE_VOICES.push(v); });
      // Голоса Voksy Live Go с сервера: библиотека Gemini 4 Live (gemini_library_voices) первой, потом 30 обычных.
      // Раньше список был только вписанный ниже — голоса библиотеки в настройки агента не попадали.
      Object.assign(GEMINI_VOICE_LABELS, o.gemini_voice_labels || {});
      if(Array.isArray(o.gemini_voices) && o.gemini_voices.length){
        const have = GEMINI_LIVE_VOICE_NAMES.map(v => v.toLowerCase());
        const lib = o.gemini_voices.filter(v => !have.includes(String(v).toLowerCase()));
        GEMINI_LIVE_VOICE_NAMES.unshift(...lib);
      }
      // Открытые селекты голоса перерисовываем, чтобы появились свои голоса (GPT-Live) и голоса библиотеки (Gemini)
      [typeof W_VOICE_IDS !== 'undefined' ? W_VOICE_IDS : null, typeof I_VOICE_IDS !== 'undefined' ? I_VOICE_IDS : null]
        .forEach(ids => {
          const sel = ids && document.getElementById(ids.lvoice);
          if(!sel) return;
          const cur = String(sel.value || '').toLowerCase();
          if(sel.querySelector('option[value="marin"]')) sel.innerHTML = liveVoiceOptionsHtml('gpt_live', cur);
          else if(sel.querySelector('option[value="aoede"]')) sel.innerHTML = liveVoiceOptionsHtml('gemini_live', cur);
        });
    }
  }catch(e){}
  document.querySelectorAll('.eng-tile [data-price-for]').forEach(el => {
    const v = voiceEnginePrices && voiceEnginePrices[el.dataset.priceFor];
    el.textContent = v != null ? `${Number(v).toLocaleString('ru-RU', {maximumFractionDigits:2})} сом` : '—';
  });
  return voiceEnginePrices;
}
const LIVE_VOICES = ['marin','cedar','alloy','ash','ballad','coral','echo','sage','shimmer','verse',
  'quartz','ripple','vesper','willow','stone','gleam','meridian','bossa','tempo','beacon','delta','cinder',
  'pearl','halo','nuri','juni','flitz','brise','sillage','nira','harema','shida','noeul',
  'calandria','compas','hornero','luciernaga','destello'];
// Голоса Gemini Live — зеркало GEMINI_LIVE_VOICES (backend/models/eleven_assistant.py); в БД — в нижнем регистре
const GEMINI_LIVE_VOICE_NAMES = ['Aoede','Kore','Leda','Zephyr','Puck','Charon','Fenrir','Orus','Callirrhoe','Sulafat',
  'Autonoe','Despina','Erinome','Laomedeia','Achernar','Gacrux','Pulcherrima','Vindemiatrix',
  'Enceladus','Iapetus','Umbriel','Algieba','Algenib','Rasalgethi','Alnilam','Schedar','Achird','Zubenelgenubi','Sadachbia','Sadaltager'];
const LIVE_ENGINE_IDS = ['gpt_live','gemini_live'];
// Свои голоса GPT-Live (prompt-to-voice, backend/services/live_voices.py): дописываются в LIVE_VOICES
// из /api/eleven-assistants/options (live_voices + live_voice_labels) в loadVoiceEnginePrices.
const LIVE_VOICE_LABELS = {};
// Подписи голосов Voksy Live Go с сервера (пол, язык, описание) — в т.ч. голосов библиотеки Gemini 4 Live
const GEMINI_VOICE_LABELS = {};
function geminiVoiceLabel(v){
  if(GEMINI_VOICE_LABELS[v]) return `${v} — ${GEMINI_VOICE_LABELS[v]}`;
  const m = (VOICE_META.gemini || {})[v];
  return m ? `${v} — ${m[0] === 'f' ? 'жен.' : 'муж.'}, ${m[1].toLowerCase()}` : v;
}
function liveVoiceOptionsHtml(engine, cur){
  const gem = engine === 'gemini_live';
  const list = gem ? GEMINI_LIVE_VOICE_NAMES.map(v => v.toLowerCase()) : LIVE_VOICES.slice();
  const names = gem ? GEMINI_LIVE_VOICE_NAMES.map(geminiVoiceLabel) : list.map(v => LIVE_VOICE_LABELS[v] || v);
  // Сохранённый голос, которого ещё нет в списке (свой голос / голос библиотеки до загрузки options), — не теряем
  // (голос другого движка при переключении плиток — не переносим: «cedar» не голос Gemini, «aoede» — не GPT-Live)
  const otherHas = gem ? LIVE_VOICES.includes(cur) : GEMINI_LIVE_VOICE_NAMES.some(v => v.toLowerCase() === cur);
  if(cur && !list.includes(cur) && !otherHas){ list.unshift(cur); names.unshift(gem ? cur : (LIVE_VOICE_LABELS[cur] || cur)); }
  // По умолчанию у Voksy Live Go — Aoede (как на сервере), а не первый голос библиотеки
  const sel = list.includes(cur) ? cur : (gem && list.includes('aoede') ? 'aoede' : list[0]);
  return list.map((v, i) => `<option value="${esc(v)}" ${v===sel?'selected':''}>${esc(names[i])}</option>`).join('');
}
let elevenVoicesCache = {};   // language → [voices]
let elevenPreviewAudio = null;

function elevenVoiceControlHtml(cur, ids){
  const lang = cur.eleven_language || 'ky';
  const model = cur.eleven_tts_model || 'eleven_v3_conversational';
  const stab = (cur.eleven_stability != null) ? Number(cur.eleven_stability) : 0.5;
  const langOpts = ELEVEN_LANGUAGES.map(l => `<option value="${l.code}" ${l.code===lang?'selected':''}>${l.title}</option>`).join('');
  const modelOpts = ELEVEN_TTS_MODELS.map(m => `<option value="${m.id}" ${m.id===model?'selected':''}>${esc(m.title)}</option>`).join('');
  const stabOpts = ELEVEN_STABILITY.map(x => `<option value="${x.v}" ${x.v===stab?'selected':''}>${esc(x.title)}</option>`).join('');
  // Новый агент (движок ещё не выбран) — Voksy Live, как у новых карточек на сервере (DEFAULT_VOICE_ENGINE)
  const engine = LIVE_ENGINE_IDS.includes(cur.eleven_voice_engine) ? cur.eleven_voice_engine : (cur.eleven_voice_engine ? 'eleven' : 'gpt_live');
  const liveVoice = String(cur.eleven_live_voice || '').toLowerCase();
  const liveOpts = liveVoiceOptionsHtml(engine, liveVoice || 'cedar');
  const isLive = LIVE_ENGINE_IDS.includes(engine);
  // В inline-обработчик — имя глобальной константы: esc() не экранирует кавычки, JSON ломал атрибут
  const idsRef = ids === W_VOICE_IDS ? 'W_VOICE_IDS' : 'I_VOICE_IDS';
  const price = id => voiceEnginePrices && voiceEnginePrices[id] != null
    ? `${Number(voiceEnginePrices[id]).toLocaleString('ru-RU', {maximumFractionDigits:2})} сом` : '…';
  const tiles = VOICE_ENGINES.map(e => `<button type="button" class="eng-tile${e.id===engine?' on':''}" data-engine="${e.id}" onclick="voiceEngineChanged(${idsRef}, '${e.id}')">
        <span class="eng-check"><i class="fas fa-check"></i></span>
        <span class="eng-head">${engineLogoHtml(e.id)}${esc(e.title)}</span>
        <span class="eng-price"><span data-price-for="${e.id}">${price(e.id)}</span> <small>/ мин</small></span>
        <span class="eng-desc">${esc(e.hint)}</span>
        <span class="eng-tags">${e.tags.map((t, i) => `<span class="eng-tag${i===0?' acc':''}">${esc(t)}</span>`).join('')}</span>
      </button>`).join('');
  setTimeout(loadVoiceEnginePrices, 0);
  return `<div class="form-group">
      <label class="form-label">Модель голоса</label>
      <input type="hidden" id="${ids.eng}" value="${engine}" data-initial="${engine}">
      <div class="eng-grid" id="${ids.eng}-tiles">${tiles}</div>
      <div class="form-hint">Цена модели списывается с кошелька за минуту разговора (посекундно).</div>
    </div>
    <div class="form-group" id="${ids.lbox}" style="${isLive ? '' : 'display:none'}">
      <label class="form-label" id="${ids.lvoice}-label">${engine === 'gemini_live' ? 'Голос Voksy Live Go' : 'Голос Voksy Live'}</label>
      <select class="form-select" id="${ids.lvoice}" data-initial="${esc(liveVoice)}">${liveOpts}</select>
    </div>
    <div id="${ids.ebox}" style="${isLive ? 'display:none' : ''}">
    <div class="form-group">
      <label class="form-label">Язык разговора <span class="hint" tabindex="0" data-hint="На этом языке агент говорит в звонке. Для кыргызского лучше голоса, отмеченные как рекомендуемые."><i class="far fa-circle-question"></i></span></label>
      <select class="form-select" id="${ids.elang}" onchange="elevenLoadVoices(${idsRef}, null)">${langOpts}</select>
    </div>
    <div class="form-group">
      <label class="form-label">Голос Voksy Voice</label>
      <select class="form-select" id="${ids.voice}" disabled data-current="${esc(cur.eleven_voice_id||'')}" data-current-name="${esc(cur.eleven_voice_name||'')}"><option value="">Загрузка голосов…</option></select>
      <div class="voice-preview" id="${ids.desc}" style="display:none"></div>
    </div>
    <div class="form-row">
      <div class="form-group"><label class="form-label">Модель синтеза</label><select class="form-select" id="${ids.emodel}">${modelOpts}</select></div>
      <div class="form-group"><label class="form-label">Подача</label><select class="form-select" id="${ids.estab}">${stabOpts}</select></div>
    </div>
    </div>`;
}

// Переключение движка: у GPT-Live свой список голосов, контролы ElevenLabs прячем.
function voiceEngineChanged(ids, value){
  const input = document.getElementById(ids.eng);
  if(input && value) input.value = value;
  document.querySelectorAll(`#${ids.eng}-tiles .eng-tile`).forEach(b => b.classList.toggle('on', b.dataset.engine === input?.value));
  const engine = input?.value || 'eleven';
  const live = LIVE_ENGINE_IDS.includes(engine);
  const lbox = document.getElementById(ids.lbox), ebox = document.getElementById(ids.ebox);
  if(lbox) lbox.style.display = live ? '' : 'none';
  if(ebox) ebox.style.display = live ? 'none' : '';
  if(live){
    // Голос в одной колонке на оба движка «речь в речь»: список и подпись меняем под движок
    const sel = document.getElementById(ids.lvoice), label = document.getElementById(ids.lvoice + '-label');
    if(sel) sel.innerHTML = liveVoiceOptionsHtml(engine, String(sel.value || '').toLowerCase());
    if(label) label.textContent = engine === 'gemini_live' ? 'Голос Voksy Live Go' : 'Голос Voksy Live';
  }
}

// Загрузить голоса аккаунта ElevenLabs для выбранного языка и заполнить селект.
async function elevenLoadVoices(ids, current){
  const sel = document.getElementById(ids.voice);
  const lang = document.getElementById(ids.elang)?.value || 'ky';
  if(!sel) return;
  const keep = current != null ? current : (sel.value || sel.dataset.current || '');
  const keepName = sel.dataset.currentName || '';
  sel.disabled = true;
  sel.innerHTML = '<option value="">Загрузка голосов…</option>';
  let voices = elevenVoicesCache[lang];
  if(!voices){
    try{
      const r = await apiFetch('/api/eleven-assistants/voices?language=' + encodeURIComponent(lang));
      if(r && r.status === 200){ voices = ((await r.json()).voices) || []; elevenVoicesCache[lang] = voices; }
    }catch(e){}
  }
  if(!voices){
    sel.innerHTML = keep ? `<option value="${esc(keep)}" data-name="${esc(keepName)}">${esc(keepName || keep)}</option>` : '<option value="">Не удалось загрузить голоса</option>';
    sel.disabled = !keep;
    return;
  }
  const opt = v => `<option value="${esc(v.voice_id)}" data-name="${esc(v.name||'')}">${esc(v.name || v.voice_id)}${v.gender ? ' · ' + (v.gender==='female'?'женский':v.gender==='male'?'мужской':v.gender) : ''}</option>`;
  const rec = voices.filter(v => v.recommended), other = voices.filter(v => !v.recommended);
  let html = '';
  if(keep && !voices.some(v => v.voice_id === keep)) html += `<option value="${esc(keep)}" data-name="${esc(keepName)}">${esc(keepName || keep)} · текущий</option>`;
  if(rec.length) html += `<optgroup label="Рекомендуем для языка">${rec.map(opt).join('')}</optgroup>`;
  if(other.length) html += `<optgroup label="${rec.length ? 'Другие голоса' : 'Голоса аккаунта'}">${other.map(opt).join('')}</optgroup>`;
  sel.innerHTML = html || '<option value="">В аккаунте нет голосов</option>';
  if(keep) sel.value = keep;
  sel.disabled = !voices.length && !keep;
  sel.onchange = () => elevenShowPreview(ids);
  elevenShowPreview(ids);
}

function elevenShowPreview(ids){
  const sel = document.getElementById(ids.voice);
  const box = document.getElementById(ids.desc);
  if(!sel || !box) return;
  const lang = document.getElementById(ids.elang)?.value || 'ky';
  const v = (elevenVoicesCache[lang] || []).find(x => x.voice_id === sel.value);
  if(!v){ box.style.display = 'none'; return; }
  const g = v.gender === 'female' ? GENDER_INFO.f : v.gender === 'male' ? GENDER_INFO.m : GENDER_INFO.n;
  const desc = [v.accent, v.age, v.description].filter(Boolean).join(' · ');
  box.style.display = 'flex';
  box.innerHTML = `<span class="voice-ava ${g.cls}"><i class="fas ${g.icon}"></i></span>
    <div class="voice-pv-txt"><b>${esc(v.name || '')} · ${g.label} голос</b><span>${esc(desc || (v.recommended ? 'Подтверждён для выбранного языка' : 'Голос из библиотеки голосов Voksy'))}</span></div>
    ${v.preview_url ? `<button class="voice-play" type="button" title="Прослушать" onclick="elevenPlayPreview('${esc(v.preview_url)}')"><i class="fas fa-play"></i></button>` : ''}`;
}

function elevenPlayPreview(url){
  try{
    if(elevenPreviewAudio){ elevenPreviewAudio.pause(); }
    elevenPreviewAudio = new Audio(url);
    elevenPreviewAudio.play().catch(()=>{});
  }catch(e){}
}

// ════════════════ INSTRUCTIONS MODAL ════════════════
function openSettingsSection(name){
  document.querySelectorAll('#settings-nav .settings-nav-item').forEach(b => b.classList.toggle('active', b.dataset.section === name));
  document.querySelectorAll('#instructions-modal-overlay .settings-section').forEach(s => s.classList.toggle('active', s.dataset.section === name));
  if(name === 'voice-msg' && typeof loadVoiceMessages === 'function') loadVoiceMessages();
  if(name === 'branding' && typeof loadBranding === 'function') loadBranding();
  if(name === 'sheet' && typeof loadAgentSheet === 'function') loadAgentSheet();
  if(name === 'site-widget' && window.VoksySiteWidget){
    // Код виджета для сайта клиента: карточка голоса агента + /ws/eleven/ (js/site-voice-widget.js)
    VoksySiteWidget.mount(document.getElementById('i-site-widget'), {
      assistantId: agentData.assistant_type === 'eleven' ? agentData.eleven_assistant_id : '',
      missingText: agentData.assistant_type && agentData.assistant_type !== 'eleven'
        ? 'Агент создан на старом голосовом движке — виджет для сайта работает с агентами на Voksy Voice и Voksy Live.'
        : 'У агента ещё нет голоса. Выберите голос в разделе «Основное» — и здесь появится код для сайта.'
    });
  }
}

function openInstructionsModal(section){
  openSettingsSection(typeof section === 'string' ? section : 'main');
  document.getElementById('i-name').value = agentData.name || '';
  document.getElementById('i-additional_instructions').value = agentData.additional_instructions || '';
  document.getElementById('i-webhook_url').value = agentData.webhook_url || '';
  document.getElementById('i-voice_additional_instructions').value = agentData.voice_additional_instructions || '';
  const goalEl = document.getElementById('i-voice_goal');
  if(goalEl){
    goalEl.value = agentData.voice_goal || '';
    const silEl = document.getElementById('i-silence_call_minutes');
    if(silEl) silEl.value = String(agentData.silence_call_minutes || 0);
    const ciEl = document.getElementById('i-call_initiative');
    if(ciEl) ciEl.value = agentData.call_initiative === 'silence_only' ? 'silence_only' : 'agent';
    const igEl = document.getElementById('i-intimate_guard');
    if(igEl) igEl.checked = !!agentData.intimate_guard;
    const igBox = document.getElementById('i-intimate-box');
    const igGroup = agentData.forbidden_group;
    if(igBox) igBox.hidden = !igGroup;
    const igHint = document.getElementById('i-intimate-hint');
    if(igHint && igGroup) igHint.textContent = 'Слово из списка — агент один раз отвечает, что таких услуг нет, больше не отвечает и не звонит этому человеку, отменяет его будущие записи и сообщает вам. Встроенный список: ' + igGroup.list + '.' + (agentData.intimate_guard_auto && igGroup.default_note ? ' ' + igGroup.default_note : '');
    const fwEl = document.getElementById('i-forbidden_words');
    if(fwEl){
      fwEl.value = agentData.forbidden_words || '';
      if(agentData.stop_words_examples) fwEl.placeholder = 'Через запятую, например: ' + agentData.stop_words_examples;
    }
    // Антиспам и лимиты звонков: значение не из списка (поставлено через API) — добавить в список, чтобы не сбросить
    [['i-reply_limit', agentData.reply_limit || 0, v => 'Не больше ' + v + ' ответов'],
     ['i-reply_limit_days', agentData.reply_limit_days || 7, v => 'Раз в ' + v + ' дн.'],
     ['i-call_max_minutes', agentData.call_max_minutes || 0, v => 'Обычный: до ' + v + ' мин'],
     ['i-wa_call_max_minutes', agentData.wa_call_max_minutes || 0, v => 'WhatsApp: до ' + v + ' мин'],
     ['i-inbound_calls_per_day', agentData.inbound_calls_per_day || 0, v => v + ' входящих от номера в день']
    ].forEach(([id, val, label]) => {
      const el = document.getElementById(id);
      if(!el) return;
      const v = String(+val || 0);
      if(![...el.options].some(o => o.value === v)) el.add(new Option(label(v), v));
      el.value = v;
    });
    if(agentData.voice_goal_default) goalEl.placeholder = 'По нише: ' + agentData.voice_goal_default;
  }
  document.getElementById('i-inbound_first_phrase').value = agentData.inbound_first_phrase || '';
  fillCallWindow();
  const vType = agentData.assistant_type || 'eleven';
  const legacy = vType !== 'eleven'
    ? `<div class="note warn"><i class="fas fa-triangle-exclamation"></i><span>Агент создан на старом голосовом движке (${esc(AGENT_TYPE_NAMES[vType] || vType)}). Новые агенты работают на Voksy Voice — перевести этого можно, создав нового агента.</span></div>`
    : '';
  document.getElementById('i-voice-group').innerHTML = legacy + voiceControlHtml(
    vType,
    {
      voice: agentData.voice,
      cartesia_voice_id: agentData.cartesia_voice_id,
      voice_speed: agentData.voice_speed,
      fish_voice_id: agentData.fish_voice_id,
      fish_latency: agentData.fish_latency,
      eleven_voice_id: agentData.eleven_voice_id,
      eleven_voice_name: agentData.eleven_voice_name,
      eleven_language: agentData.eleven_language,
      eleven_tts_model: agentData.eleven_tts_model,
      eleven_stability: agentData.eleven_stability,
      eleven_voice_engine: agentData.eleven_voice_engine,
      eleven_live_voice: agentData.eleven_live_voice,
    },
    I_VOICE_IDS
  );
  if(vType === 'eleven') elevenLoadVoices(I_VOICE_IDS, agentData.eleven_voice_id || '');

  const ms = document.getElementById('i-orchestrator_model');
  ms.innerHTML = modelOptionsHtml(orchestratorModels);
  ms.value = agentData.orchestrator_model || (orchestratorModels[0]?.slug || '');
  ms.onchange = () => {
    const m = orchestratorModels.find(x => x.slug === ms.value);
    document.getElementById('i-model-desc').innerHTML = modelHintHtml(m);
  };
  ms.onchange();

  fillPhoneSelect('i-phone-number');
  loadPhoneNumbers().then(() => fillPhoneSelect('i-phone-number'));

  // Публичный API — статус подгружаем асинхронно (не блокируем открытие модалки)
  const pubWrap = document.getElementById('i-public-access');
  if(pubWrap) pubWrap.innerHTML = '<div class="form-hint">Загрузка…</div>';
  loadPublicAccess();

  document.getElementById('instructions-modal-overlay').classList.remove('hidden');
}

// ── Окно звонков (раздел «Звонки»): working_hours_start/end + call_window_enabled.
// Бэкенд: agent_tools.call_window — им пользуются проверки звонка и планировщик.
function fillCallWindow(){
  const opts = (from, to) => Array.from({length: to - from + 1}, (_, i) => from + i)
    .map(h => `<option value="${h}">${String(h).padStart(2, '0')}:00</option>`).join('');
  const s = document.getElementById('i-working_hours_start');
  const e = document.getElementById('i-working_hours_end');
  s.innerHTML = opts(0, 23);
  e.innerHTML = opts(1, 24);
  s.value = String(agentData.working_hours_start ?? 9);
  e.value = String(agentData.working_hours_end ?? 20);
  document.getElementById('i-call_window_enabled').checked = agentData.call_window_enabled !== false;
  callWindowToggled();
}

function callWindowToggled(){
  const on = document.getElementById('i-call_window_enabled').checked;
  document.getElementById('i-call-window-hours').style.display = on ? '' : 'none';
  document.getElementById('i-call-window-hint').textContent = on
    ? 'Время Бишкека. Звонок на время вне окна агент перенесёт на ближайшее разрешённое.'
    : 'Агент звонит в любое время суток. Не забудьте включить обратно после тестов — клиентов ночью лучше не беспокоить.';
}

// Поля окна звонков для PUT /api/agent/ или null, если «с» не раньше «до».
function readCallWindow(){
  const enabled = document.getElementById('i-call_window_enabled').checked;
  const start = parseInt(document.getElementById('i-working_hours_start').value, 10);
  const end = parseInt(document.getElementById('i-working_hours_end').value, 10);
  if(enabled && !(start < end)){
    showToast('Время звонков: «с» должно быть раньше, чем «до»', 'error');
    return null;
  }
  return { call_window_enabled: enabled, working_hours_start: start, working_hours_end: end };
}

function closeInstructionsModal(){
  document.getElementById('instructions-modal-overlay').classList.add('hidden');
}

async function saveInstructions(){
  const btn = document.getElementById('instructions-save-btn');
  // Незаполненные <…> из шаблона агент произнёс бы дословно (js/instruction-templates.js)
  if(window.VoksyInstructionTemplates && !VoksyInstructionTemplates.confirmFilled([
      document.getElementById('i-additional_instructions').value,
      document.getElementById('i-voice_additional_instructions').value])) return;
  btn.disabled = true;
  btn.innerHTML = '<div class="spinner" style="width:15px;height:15px;border-width:2px"></div> Сохранение...';

  const callWindow = readCallWindow();
  if(!callWindow){
    btn.disabled = false; btn.innerHTML = '<i class="fas fa-check"></i> Сохранить';
    openSettingsSection('calls');
    return;
  }
  const body = {
    ...callWindow,
    name: document.getElementById('i-name').value || agentData.name,
    additional_instructions: document.getElementById('i-additional_instructions').value,
    webhook_url: document.getElementById('i-webhook_url').value.trim() || null,
    voice_additional_instructions: document.getElementById('i-voice_additional_instructions').value,
    ...(document.getElementById('i-voice_goal') ? {voice_goal: document.getElementById('i-voice_goal').value.trim()} : {}),
    ...(document.getElementById('i-silence_call_minutes') ? {silence_call_minutes: +document.getElementById('i-silence_call_minutes').value || 0} : {}),
    ...(document.getElementById('i-call_initiative') ? {call_initiative: document.getElementById('i-call_initiative').value} : {}),
    ...(document.getElementById('i-intimate-box') && !document.getElementById('i-intimate-box').hidden ? {intimate_guard: document.getElementById('i-intimate_guard').checked} : {}),
    ...(document.getElementById('i-forbidden_words') ? {forbidden_words: document.getElementById('i-forbidden_words').value.trim()} : {}),
    ...(document.getElementById('i-reply_limit') ? {
        reply_limit: +document.getElementById('i-reply_limit').value || 0,
        reply_limit_days: +document.getElementById('i-reply_limit_days').value || 7,
        call_max_minutes: +document.getElementById('i-call_max_minutes').value || 0,
        wa_call_max_minutes: +document.getElementById('i-wa_call_max_minutes').value || 0,
        inbound_calls_per_day: +document.getElementById('i-inbound_calls_per_day').value || 0} : {}),
    inbound_first_phrase: document.getElementById('i-inbound_first_phrase').value.trim() || null,
    orchestrator_model: document.getElementById('i-orchestrator_model').value,
    ...readVoiceBody(agentData.assistant_type || 'eleven', I_VOICE_IDS),
  };
  try {
    // Номер агента — отдельным запросом (привязка входящих + номер исходящих)
    if(!(await savePhoneSelection('i-phone-number'))){
      btn.disabled = false; btn.innerHTML = '<i class="fas fa-check"></i> Сохранить';
      return;
    }
    const r = await apiFetch(API + '/', { method: 'PUT', body: JSON.stringify(body) });
    if(r && r.status === 200){
      agentData = await r.json();
      renderAgentHeader();
      closeInstructionsModal();
      showToast('Настройки сохранены', 'success');
    } else {
      const err = await r?.json().catch(() => ({}));
      showToast(errText(err.detail ?? err.message), 'error');
    }
  } catch(e) {
    showToast('Ошибка сети', 'error');
  }
  btn.disabled = false;
  btn.innerHTML = '<i class="fas fa-check"></i> Сохранить';
}


// ════════════════ ГЕНЕРАЦИЯ И ПРАВКА ИНСТРУКЦИЙ ════════════════
// «Сгенерировать по описанию» / «Добавить правку» (10.11.2026): окно — общий модуль js/instruction-builder.js,
// сервер пишет текст (POST /api/agent/instructions/generate|refine) и ничего не сохраняет. «Готово» сохраняет
// только это поле, остальные настройки окна не трогаются.
function openInstructionBuilder(mode, kind){
  if(!window.VoksyInstructionBuilder){ showToast('Обновите страницу', 'error'); return; }
  const field = kind === 'voice' ? 'voice_additional_instructions' : 'additional_instructions';
  const ta = document.getElementById('i-' + field);
  VoksyInstructionBuilder.open({
    mode, kind,
    request: async (path, body) => {
      const r = await apiFetch(API + path, { method: 'POST', body: JSON.stringify(body) });
      const data = r ? await r.json().catch(() => ({})) : {};
      return { ok: !!(r && r.ok), data };
    },
    getCurrent: () => (ta ? ta.value : (agentData && agentData[field]) || ''),
    onApply: async (text) => {
      const r = await apiFetch(API + '/', { method: 'PUT', body: JSON.stringify({ [field]: text }) });
      if(!r || r.status !== 200){
        const err = r ? await r.json().catch(() => ({})) : {};
        showToast(errText(err.detail ?? err.message), 'error');
        return false;
      }
      agentData = await r.json();
      if(ta) ta.value = text;
      showToast(kind === 'voice' ? 'Инструкция для звонков сохранена' : 'Инструкция для переписки сохранена', 'success');
      return true;
    },
  });
}


// ════════════════ PUBLIC API ACCESS ════════════════
// Публичный HTTP-канал приёма заявок «сервер-к-серверу».
// Backend: GET/PUT /api/agent/public-access, POST /public-access/regenerate.
let publicAccessState = null;

async function loadPublicAccess(){
  try{
    const r = await apiFetch(API + '/public-access');
    if(!r || r.status !== 200){ renderPublicAccess(); return; }
    publicAccessState = await r.json();
  }catch(e){ publicAccessState = null; }
  renderPublicAccess();
}

function renderPublicAccess(){
  const wrap = document.getElementById('i-public-access');
  if(!wrap) return;
  const s = publicAccessState || {};
  const enabled = !!s.enabled;

  const toggleRow = `<div class="pub-row">
      <label class="form-label" style="margin:0">Приём заявок включён</label>
      <label class="switch"><input type="checkbox" ${enabled?'checked':''} onchange="togglePublicAccess(this.checked)"><span class="slider"></span></label>
    </div>`;

  if(!enabled){
    wrap.innerHTML = toggleRow +
      '<div class="form-hint">Выключено. Включите тумблер — появятся ссылка, секретный ключ и инструкция.</div>';
    return;
  }

  const url = s.endpoint_url || '';
  const key = s.api_key || '';
  const curl =
`curl -X POST "${url}" \\
  -H "X-Api-Key: ${key}" \\
  -H "Content-Type: application/json" \\
  -d '{"name":"Иван","phone":"+79991234567","comment":"хочу демо"}'`;

  wrap.innerHTML = toggleRow + `
    <div class="form-group">
      <label class="form-label">Ссылка для обращения</label>
      <div class="pub-copy-row">
        <input type="text" class="form-input" id="i-pub-url" value="${esc(url)}" readonly>
        <button class="btn btn-secondary" type="button" title="Скопировать" onclick="copyPublicField('i-pub-url')"><i class="fas fa-copy"></i></button>
      </div>
    </div>
    <div class="form-group">
      <label class="form-label">Секретный ключ</label>
      <div class="pub-copy-row">
        <input type="password" class="form-input" id="i-pub-key" value="${esc(key)}" readonly>
        <button class="btn btn-secondary" type="button" title="Показать/скрыть" onclick="togglePubKeyVisible()"><i class="fas fa-eye" id="i-pub-key-eye"></i></button>
        <button class="btn btn-secondary" type="button" title="Скопировать" onclick="copyPublicField('i-pub-key')"><i class="fas fa-copy"></i></button>
      </div>
      <div class="form-hint">Держите ключ в секрете — он даёт доступ к вашему агенту. <a href="#" onclick="regeneratePublicKey();return false;">Перевыпустить ключ</a> (старый сразу перестанет работать).</div>
    </div>
    <div class="form-group">
      <label class="form-label">Как обращаться</label>
      <div class="form-hint" style="margin-bottom:6px">POST-запрос на ссылку выше. Ключ — в заголовке <code>X-Api-Key</code> (или <code>Authorization: Bearer</code>). Тело — любой JSON или текст: агент разберёт заявку, заведёт клиента и запишет её в карточку. Ответ — подтверждение <code>{"reply": "Заявка принята: …", "actions": [...]}</code>. Не больше 30 заявок в минуту. Пример:</div>
      <pre class="pub-code">${esc(curl)}</pre>
    </div>`;
}

async function togglePublicAccess(want){
  try{
    const r = await apiFetch(API + '/public-access', { method:'PUT', body: JSON.stringify({ enabled: !!want }) });
    if(r && r.status === 200){
      publicAccessState = await r.json();
      renderPublicAccess();
      showToast(want ? 'Публичный приём включён' : 'Публичный приём выключен', 'success');
    } else {
      const err = await r?.json().catch(()=>({}));
      showToast(errText(err.detail ?? err.message), 'error');
      renderPublicAccess(); // откатить тумблер к фактическому состоянию
    }
  }catch(e){ showToast('Ошибка сети','error'); renderPublicAccess(); }
}

async function regeneratePublicKey(){
  if(!confirm('Перевыпустить секретный ключ? Старый ключ сразу перестанет работать.')) return;
  try{
    const r = await apiFetch(API + '/public-access/regenerate', { method:'POST' });
    if(r && r.status === 200){
      publicAccessState = await r.json();
      renderPublicAccess();
      showToast('Ключ перевыпущен','success');
    } else {
      const err = await r?.json().catch(()=>({}));
      showToast(errText(err.detail ?? err.message), 'error');
    }
  }catch(e){ showToast('Ошибка сети','error'); }
}

function togglePubKeyVisible(){
  const inp = document.getElementById('i-pub-key');
  const eye = document.getElementById('i-pub-key-eye');
  if(!inp) return;
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  if(eye) eye.className = show ? 'fas fa-eye-slash' : 'fas fa-eye';
}

async function copyPublicField(id){
  const inp = document.getElementById(id);
  if(!inp) return;
  const val = inp.value || '';
  try{
    if(navigator.clipboard && window.isSecureContext){
      await navigator.clipboard.writeText(val);
    } else {
      const prevType = inp.type; inp.type = 'text';
      inp.select(); inp.setSelectionRange(0, 99999);
      document.execCommand('copy');
      inp.type = prevType;
    }
    showToast('Скопировано','success');
  }catch(e){ showToast('Не удалось скопировать','error'); }
}


