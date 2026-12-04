# Агент обзвона Voksy AI — фронтенд страницы `/static/agent.html`

Дашборд **автономного агента для обзвонов** (не путать с `agents.html` — старой страницей
OpenAI-ассистентов, закрытой редиректом).

**Голос новых агентов — только ElevenLabs** (`assistant_type='eleven'`, OpenAI Realtime ведёт
диалог текстом, озвучивает ElevenLabs, серверные ключи; хендлер `backend/websockets/handler_eleven.py`).
Мастер не предлагает выбор провайдера; голос, язык, модель синтеза и «подача» выбираются на шаге
«Модель и голос» и в настройках (`elevenVoiceControlHtml`, голоса аккаунта — `/api/eleven-assistants/voices`).
В том же контроле — «Модель голоса»: ElevenLabs или OpenAI GPT-Live (`eleven_voice_engine` =
`eleven | gpt_live`, голос GPT-Live — `eleven_live_voice`, список `LIVE_VOICES` — зеркало
`backend/websockets/live_client.py`; переключение прячет контролы ElevenLabs — `voiceEngineChanged`).
Тип агента при этом остаётся `eleven`, меняется только движок карточки голоса. С 28.11.2026 НОВЫЙ агент по умолчанию — Voksy Live (`gpt_live`, `DEFAULT_VOICE_ENGINE` в `models/eleven_assistant.py`; в мастере плитка Voksy Live выбрана сразу), у существующих движок не меняется.
Старые типы (`gemini | openai | cartesia | yandex | cascade | fish`) остаются у уже созданных агентов:
их контролы голоса сохранены, в настройках показывается предупреждение.

**Телефония — только собственный SIP-шлюз.** Номер агента: карточка «Номер агента» и раздел
настроек «Звонки» (`agent/phone.js`, `GET /api/agent/phone-numbers`, `PUT /api/agent/phone-number`).
Агента можно создать без номера — работают чат, Telegram и Instagram; пока номеров нет, выбор
заблокирован и показывается пояснение. Там же — **окно звонков**: переключатель «Ограничивать время
звонков» (`call_window_enabled`) и часы «с / до» (`working_hours_start` / `working_hours_end`, Бишкек,
«до» не включительно, до 24) — `fillCallWindow` / `callWindowToggled` / `readCallWindow` в
`instructions-voice.js`, уходят в `PUT /api/agent/`. Бэкенд читает их через
`agent_tools.call_window(agent)` в проверках звонка и в планировщике (`TaskScheduler._dial_gate`). Выбранный номер = номер исходящих + входящие на него идут
агенту (PostCall по стенограмме, см. `backend/services/agent_call_finalizer.py`).

**Вёрстка — дизайн-система Voksy AI**, каркас C (`design-system/04-pages-cabinet.md` §1):
`<html class="vf">`, `/static/css/voksiai.css` → `agent/agent.css` (алиасы старых переменных на
токены `--vf-*`), иконки — мост Font Awesome → Lucide из `/static/js/ui.js` (разметка по-прежнему
`<i class="fas fa-…">`; нового имени нет в `FA_MAP` — добавьте туда и символ в `/static/icons/ui.svg`).
Раскладка: топбар (лого → кабинет, кнопки шторок, переключатель агентов, «новый чат», тумблер
активности, кредиты, справка/удаление/выход) + `.main-layout` (grid): шторка «Работа» (статистика,
ближайшие задачи, последние звонки, история) — чат — шторка «Агент» (настройки, инструкции агента, номер,
знания и файлы, коннекторы, Telegram-бот, кредиты). Шторки открыты по умолчанию, скрываются кнопками
в топбаре, шевронами в заголовках, «язычками» у краёв чата и клавишами `[` / `]`
(`agent/panels.js`, состояние `localStorage.agent_panels_v1`). ≤1100px — панели уезжают в drawer.
Настройки агента — модалка с навигацией слева: Основное / Оркестратор / Правила общения / Звонки / Голосовые сообщения / Google Таблица / Фирменный стиль / Голос на сайте / Публичный API
(`openInstructionsModal(section)`, `openSettingsSection`).

Ошибки API приходят в поле `message` (глобальный обработчик приложения), поэтому везде
`errText(err.detail ?? err.message)`.

Эта папка (`backend/static/agent/`) содержит результат разбиения исходного
монолитного `agent.html` (~3700 строк) на стили + доменные скрипты.

- **Прод-URL:** `https://voksyai.online/static/agent.html`
- **Как раздаётся:** статикой через `app.mount("/static", StaticFiles(...))` в `app.py`.
  Отдельного backend-роута для самой страницы нет — это чистый фронтенд.

---

## 1. Архитектура разбиения

`agent.html` теперь — только разметка (`<body>`: nav, wizard, 3-колоночный layout,
mobile drawer, ~13 модалок). Стили вынесены в `agent.css`, логика — в 14 JS-файлов.

### Важно: это КЛАССИЧЕСКИЕ скрипты, не ES-модули
- Подключаются обычными `<script src>` (без `type="module"`).
- **Все функции и top-level `let/const` — глобальные** и видны между всеми
  файлами `agent/*.js` (классические скрипты делят одно глобальное лексическое
  окружение) и из inline-`onclick="fn()"` в разметке.
- Поэтому **разнести логику можно было без единой правки 63 inline-onclick**.

### Правила, которые НЕЛЬЗЯ нарушать
1. **Каждое имя `let/const` объявляется ровно один раз** во всём наборе файлов.
   Дубликат → `SyntaxError: redeclaration` и вся страница падает.
2. **Каждая функция определяется один раз.** Имена — глобальные, коллизии молча
   перетирают друг друга.
3. **Порядок подключения:** `core.js` первым, `init.js` последним. Между ними
   порядок не критичен (функции вызываются в runtime, не на загрузке), но менять
   без нужды не стоит. Список и порядок — в конце `agent.html`.
4. Любую новую глобальную переменную состояния клади в файл её домена (или в
   `core.js`, если шарится между доменами) — и только туда.

---

## 2. Карта файлов

| Файл | Домен | Основные функции / состояние | Backend |
|------|-------|------------------------------|---------|
| `agent.css` | Все стили страницы | — | — |
| `core.js` | Ядро + общие хелперы. **Грузится первым.** | `apiFetch`, `withAgentId`, `handle402`, `getToken`; константы `API`, `TG_API`, `CREDITS_API`, `STAGE_META`, `STAGE_ORDER`, `VOICE_META`*; состояние `agentData`, `currentAgentId`, `agentsList`, `creditsState`…; хелперы `esc`, `fmtDate`, `mskParts`, `relTime`, `pluralRu`, `mskInputToUtc`, `utcToMskInput`, `renderMarkdown`, `showToast`, `stageBadge`, `decisionRu/Badge`, `taskChannelBadge` (бейдж Telegram у задач с `channel="telegram"`), `messengerSettingsHtml` (поля «агент молчит после вашего сообщения» и «отвечать через» в окнах WhatsApp / Telegram / Instagram), `contactAiPause`, `errText`, `downloadAuthedFile`; цена моделей оркестратора — `fmtCredits`, `modelCallCost`, `modelOptionsHtml`, `modelHintHtml` (используются обоими селектами модели — в модалке настроек и в визарде; только текст, без цветовой индикации) | — |
| `salon-mode.js` | **Салонный вид страницы** (Voksy Beauty, шаг 1.6а; грузится сразу после `core.js`): `window.AGENT_SALON` по `localStorage.vf_business.beauty` (без кэша — `/api/users/me` и перерисовка вкладок, приветствия, инструкций). Подсказки чата — `SALON_SUGGESTIONS` в `chat.js`, вкладки — `SALON_TABS` в `tabs.js` («Записи» ведёт на `/static/booking.html`), первая карточка слева — «Записи сегодня», карточка «Записи на сегодня», названия инструкций «Наши клиенты», «Правила записи и цели» | `loadSalonToday` (зовёт и `loadStats`) | `/api/booking/overview`, `/api/users/me` |
| `credits.js` | Кредиты и подписка оркестратора | `loadCredits`, `renderCreditsBadge`, `onSubAction`, `openCreditsModal`, `purchasePackage`, `subscribeAgent`, `openBillingModal`, `openFinikPayment` | `/api/credits/*` |
| `agent-switcher.js` | Мультиагент (v3.1) | `initAgents`, `renderAgentSwitcher`, dropdown, `loadCurrentAgent`, `selectAgent`, `openNewAgentWizard`, `showDashboard`, `renderAgentHeader`, `renderDocsGrid`, `deleteAgent` | `/api/agent` (`/list`, `/`, `/create`) |
| `dashboard.js` | Раскладка/drawer + дашборд | `applyLayout`, `openDrawer`, `closeDrawer`, `_collectMigrations`, `loadStats`, `loadRecentCalls`, `loadTasks` | `/api/agent/stats`, `/calls`, `/tasks` |
| `tasks-calendar.js` | Календарь задач (модалка) | `openTasksCalendar`, `tcalDeleteAllTasks`, `tcalDeleteDayTasks`, семейство `_tcal*` | `/api/agent/tasks` (GET/DELETE bulk), `/tasks/{id}` |
| `chat.js` | Чат с оркестратором (стриминг) + голосовой ввод (STT) | `sendMessage`, `handleStreamEvent`, `createStreamingBubble`, `addAgentBubble`, `newChat`, `renderWelcome`, `suggestionClick`, `showTyping`, `toggleRecording`, `onRecordingStop` (запись с микрофона → распознанный текст в поле ввода) | `/api/agent/chat`, `/chat/stream`, `/chat/clear`, `/transcribe` |
| `voice-chat.js` | **Голосовой разговор с агентом** (ветка `0811-voice-jarvis`), IIFE `window.VoksyVoice` (+ обёртки `openVoiceChat`/`closeVoiceChat`): кнопка `#chat-voice` «Поговорить» (скрыта на Старте; клавиша V) → полноэкранная тёмная сцена `.vv` (стили `/static/css/voice-live.css`, общие с Telegram Mini App `voice-live.html`): шар на canvas (свечение — CSS `.vv-glow`, автоснижение качества), субтитры, карточки (`owner.dashboard` в начале + `result.card` функций: stats с графиком / client / list / funnel / balance / done и **report** — инфографика отчёта: блоки (`card.scenes`) скрыты и загораются по очереди, когда в речи агента слышно их слово-подсказку `cue` (`reportSync` на `transcript.delta`); агент молчит 2,6 с или кончил реплику — блок показывается сам), быстрые команды (`text.input`), настройки ⚙ — обращение (по имени / шеф / босс / своё, на вы / на ты) и голос → `prefs.save`, тап по шару или пробел — прервать агента, клавиша M — микрофон. Звук: AudioContext на родной частоте; ворклет `vv-mic` (16 кГц PCM16 по 40 мс) и `vv-out` (свой буфер с адаптивным запасом, drain, clear); без AudioWorklet — ScriptProcessor + AudioBufferSourceNode. Эхо-ворота, вибро в Telegram, Wake Lock. После «Закончить» реплики остаются в чате (`addBubble`, «🎙 Разговор голосом») | `VoksyVoice.open(opts)` / `close()`; внутреннее состояние `S` (не глобальное). `opts.demo` — демонстрация посторонним: сокет `/ws/demo-voice`, без шестерёнки настроек, свои подсказки | `/ws/agent-voice`, `/ws/demo-voice` |
| `instructions-voice.js` | Модалка документов + модалка настроек (секции) + выбор голоса | `openEditModal`, `saveEdit`, `openInstructionsModal(section)`, `openSettingsSection`, `saveInstructions`, `voiceControlHtml`, `elevenVoiceControlHtml`, `elevenLoadVoices`, `readVoiceBody`, `loadModels`, `toggleActive` | `/api/agent/` (PUT), `/orchestrator-models`, `/api/eleven-assistants/voices` |
| `telegram.js` | Telegram-бот агента | `loadTelegramStatus`, `renderTelegramModal`, `tgManageBlock` + `tgWatchLink` (кнопка «Подключить мой Telegram»: ссылка `link_url` привязывает чат и включает бота, окно само обновляется), `connectTelegramBot`, `toggleTelegramEnabled`, `addTelegramChat`, `testTelegram`, `disconnectTelegramBot` | `/api/agent/telegram/*` |
| `telegram-account.js` | ЛИЧНЫЙ Telegram-аккаунт агента (MTProto): трёхшаговая модалка (телефон → код → пароль 2FA), тумблер автоответа, охват contacts/all. Строка живёт в списке коннекторов — `connectors.js` зовёт `tgAccountConnectorRowHtml`/`tgAccountSummaryHtml`/`tgAccountAvailable` | `loadTgAccount`, `openTgAccountModal`, `renderTgAccountModal`, `tgAccStart/VerifyCode/VerifyPassword/Restart`, `tgAccToggleAutoReply`, `tgAccSetScope`, `tgAccDisconnect`; состояние `tgAccState`, константа `TG_ACC_API` | `/api/agent/telegram-account/*` |
| `whatsapp-account.js` | WhatsApp агента (Evolution API, неофициально): модалка «Подключить → QR-код» с опросом `/qr` раз в 3 с, тумблер автоответа, охват contacts/all, лимит новых чатов в сутки, отключение. Строка в списке коннекторов — `connectors.js` зовёт `waAccountConnectorRowHtml`/`waAccountSummaryHtml`/`waAccountAvailable`; тред WhatsApp в карточке контакта (`c.whatsapp`), бейдж канала в `calls.js` | `loadWaAccount`, `openWaAccountModal`, `closeWaAccountModal`, `renderWaAccountModal`, `waAccConnect`, `waAccPoll`, `waAccSave`, `waAccDisconnect`; состояние `waAccState`, `waQrTimer`, константа `WA_ACC_API` | `/api/agent/whatsapp/*` |
| `/static/js/wa-calls.js` (общий с `start-bot.html`) | «Звонки WhatsApp»: агент отвечает на звонки WhatsApp. `connectors.js` кладёт `<div id="wa-calls-row">` в список коннекторов и зовёт `mountWaCallsRow()` → `VoksyWaCalls.mount(el, {agentId})`: строка со статусом и переключателем «Агент включён/выключен», окно подключения (риск → QR), настройки (исходящие на full, лимит, первая фраза, отвязать). IIFE, глобально только `window.VoksyWaCalls` | `mount`, `reload`, `state` | `/api/agent/wa-calls*` |
| `/static/js/ig-requests.js` (общий с `start-bot.html`) | «Новые клиенты из «Запросов»» Instagram (03.12.2026): `connectors.js` кладёт `<div id="ig-requests-row">` под строкой Instagram и зовёт `VoksyIgRequests.mount(el, {agentId})`: вход в Instagram (логин, пароль, код 2FA / «Это вы?»), раз в минуту сервер принимает «Запросы» и «Скрытые запросы», чтобы бот видел новых клиентов; настройки, «Проверить сейчас», «Отключить». IIFE, глобально только `window.VoksyIgRequests` | `mount`, `reload`, `state` | `/api/agent/instagram-requests*` |
| `/static/js/site-voice-widget.js` (общий с `start-bot.html`) | «Голос на сайте» (04.12.2026): раздел настроек `site-widget` — код виджета для сайта клиента с карточкой голоса агента (`agentData.eleven_assistant_id`, `/ws/eleven/`), позиция кнопки, «Скопировать код», «Проверить» (`eleven-test.html?id=`). `openSettingsSection('site-widget')` зовёт `VoksySiteWidget.mount`. IIFE, глобально только `window.VoksySiteWidget` | `mount`, `code` | — (сервер: `/static/widget.js`, `/ws/eleven/{id}`) |
| `contacts.js` | CRM-контакты | `saveContact`, `openContactsListModal`, `loadContactsList`, `openContactDetailsModal`, `renderContactDetails`, `cdTask*`, `_cdSmsBubble` (переписка в карточке; `sent_by='owner'` → «Вы»), `saveContactInfo`, `changeContactStage`; пауза агента в переписке — блок `aiPauseBlockHtml` вверху карточки, `pauseContactAgent` / `resumeContactAgent`, значок `aiPauseBadge` (список и `pipeline.js`) | `/api/agent/contacts*`, `POST/DELETE /contacts/{id}/ai-pause` |
| `calls.js` | История звонков (модалка) | `openCallsModal`, `renderCallExpanded` (channel-aware: `call.channel` sms/telegram/call; запланированная отправка — `postcall_log.call_direction === 'telegram_outbound'`, бейджи «Отправлено/Без отправки», подпись «Инструкция запланированного сообщения»), `toggleCallCard`; `POSTCALL_TOOL_LABELS` (все тулы PostCall, вкл. `schedule_telegram_message`) | `/api/agent/calls`, `/calls/{id}` |
| `history.js` | История работы агента (правая колонка): лента последних 100 фоновых задач PreCall/PostCall — звонки + обработка входящих SMS, с раскрытием в `renderCallExpanded` | `loadAgentHistory`; константа `AGENT_HISTORY_LIMIT` | `/api/agent/calls?limit=100` |
| `import.js` | Импорт контактов (xlsx/csv, 3 шага) | `openImportModal`, `handleImportFile`, `renderImportPreview`, `onImportTasksToggle` (ползунок авто-задач), `executeImport`, `finishImport`; состояние `importState` | `/api/agent/contacts/import/*` (execute: `create_tasks`) |
| `pipeline.js` | Воронка-канбан (drag&drop) | `openPipelineModal`, `loadPipeline`, `pipelineCard`, `plDragStart/End/Over/Leave`, `plDrop` | `/api/agent/pipeline`, `PATCH /contacts/{id}/status` |
| `knowledge-base.js` | **Карточка «Знания и файлы»** в шторке (ветка `1610-kb-calls`). Сами знания и библиотека переехали на отдельную страницу `/static/agent-knowledge.html` (`js/agent-knowledge.js`) — раньше это были две соседние модалки, хотя один и тот же файл нужен и как отправляемый клиенту, и как источник ответов. Здесь осталась сводка: сколько записей в разделах и сколько агент **знает наизусть на звонке** (поле `voice` ответа `/knowledge` — тот же расчёт, что уходит в промпт звонка, `backend/services/agent_voice_context.py`) | `loadKnowledgeBaseStatus`, `renderKnowledgeBaseBlock`, `openKnowledgePage`; состояние `knowledgeBaseState`, константа `KB_API` | `/api/agent/knowledge` |
| `files.js` | Остаток библиотеки файлов на странице агента (ветка `1610-kb-calls`): счётчик для карточки «Знания и файлы» и скачивание по подписанной ссылке. Список, загрузка, удаление и роли файлов — на странице «Знания агента». `downloadAgentFile` зовут карточка контакта (вложения клиента) и раздел «Фирменный стиль» (просмотр логотипа) | `loadAgentFiles`, `downloadAgentFile`; состояние `agentFilesState`, `AGENT_FILE_ERRORS` | `/api/agent/files*` |
| `connectors.js` | Внешние коннекторы (Google Календарь, Gmail, Instagram через Composio) | `loadConnectors`, `renderConnectorsBlock`, `openConnectorsModal`, `renderConnectorsList`, `connectConnector`, `disconnectConnector`; состояние `connectorsState`, `CONNECTOR_META` (icon — полный класс FA, у Instagram `fa-brands`). OAuth-возврат ловится через `postMessage` и `?connector=&status=`. Instagram — обмен DM: входящие забирает `backend/core/instagram_poller.py`, отправка — тулза `instagram_send_message`, история в `agent_instagram_messages`, тред виден в карточке контакта | `/api/agent/connectors` (GET / `{toolkit}/connect` POST / `callback` GET / `{toolkit}` DELETE) |
| `voice-messages.js` | Голосовые сообщения агента (Telegram, WhatsApp): раздел «Голосовые сообщения» модалки настроек — движок озвучки (плитки ElevenLabs / OpenAI · голоса GPT-Live, `VOICE_MSG_ENGINES`), голос ElevenLabs (по умолчанию как в звонках), язык, подача (по умолчанию Creative) или голос GPT-Live, доля голосовых в режиме «агент решает сам», «Прослушать» (MP3 из `/preview`, списывает кредиты), сводка режимов каналов. Сохраняется сразу. Режим «Голосовые ответы» — в окнах WhatsApp/Telegram (`messengerSettingsHtml`, `VOICE_REPLY_OPTIONS` в `core.js`) | `loadVoiceMessages` (зовёт `openSettingsSection('voice-msg')`), `renderVoiceMessages`, `saveVoiceMessages`, `previewVoiceMessage`; состояние `voiceMsgState` | `/api/agent/voice-messages` (GET/PUT), `/voice-messages/preview` (POST) |
| `branding.js` | Фирменный стиль документов агента: раздел **«Фирменный стиль»** модалки настроек (назывался «Документы» — три разных раздела с этим словом разведены в ветке `1610-kb-calls`) — логотип (загружается в библиотеку файлов, id → `brand_logo_file_id`), цвет шапки (палитра `BRAND_COLORS` + своё `#RRGGBB`), название компании и контакты в подвале. Этим оформляются PDF тулзы `create_document` (`backend/services/document_design.py`). Пусто → нейтральный стиль без логотипа. Сохраняется сразу | `loadBranding` (зовётся из `openSettingsSection('branding')`), `renderBranding`, `brandSetColor`, `brandUploadLogo`, `brandRemoveLogo`, `saveBranding`; состояние `brandingState` | `PUT /api/agent/` (поля `brand_*`), `POST /api/agent/files` |
| `onboarding.js` | Обучающая карусель перед мастером (5 слайдов про суть автономного агента). Показывается из `showWizard()` всегда при создании, с «Пропустить». | `startOnboarding(onDone)`, `renderOnboarding`, `obNext/obBack/obSkip`, `finishOnboarding`; состояние `obStep`, `OB_SLIDES` | — |
| `wizard.js` | Мастер создания агента (9 шагов 0..8), всегда ElevenLabs | `showWizard` (→ `startOnboarding` → `openWizardSteps`), `renderWizard`, `renderStep0` (голос ElevenLabs + статус номера), `submitCreate`, `renderCreation`, `persistWizard`; состояние `wizardData`, `wizardStep` | `/api/agent/create`, `/api/agent/phone-numbers` |
| `phone.js` | Номер агента (собственная телефония) | `loadPhoneNumbers`, `renderPhoneBlock`, `fillPhoneSelect`, `savePhoneSelection`, `formatPhone`; состояние `phoneState` | `/api/agent/phone-numbers`, `/api/agent/phone-number` |
| `panels.js` | Шторки «Работа»/«Агент» | `initPanels`, `togglePanel`, `applyPanels`; `PANELS_KEY`, `panelsState` | — |
| `inbox-overlay.js` | Инбокс поверх страницы агента (ветка `0411-inbox`): кнопка `#inbox-btn` в топбаре, iframe `/static/inbox.html?embed=1` создаётся заранее и только показывается/прячется (Esc, клавиша `I`), бейдж `#inbox-badge`, «Открыть в CRM» → `switchTab('clients')` + `openContactDetailsModal`. IIFE, глобально только `window.VoksyInbox` | `VoksyInbox.open/close/toggle`; сообщения `inbox:close`, `inbox:unread`, `inbox:open-crm` | `/api/inbox/*` (внутри iframe) |
| `init.js` | **Точки входа. Грузится последним.** | главный `DOMContentLoaded`, `window 'focus'` (рефреш кредитов), `keydown Esc` (закрыть модалки) | — |

\* `VOICE_META`/`OPENAI_VOICES`/`GEMINI_VOICES` физически лежат в `instructions-voice.js`
(рядом с UI выбора голоса); прочие общие константы — в `core.js`.

---

## 3. Поток данных и общие механизмы

Всё в `core.js`:

- **`apiFetch(url, options)`** — единственная обёртка над `fetch`. Делает:
  - подставляет `Authorization: Bearer <token>` из `localStorage.auth_token`;
  - `401` → чистит токен и редиректит на `/static/login.html`;
  - `402` → `handle402()` (см. ниже);
  - прогоняет URL через `withAgentId()`.
- **`withAgentId(url)`** — для мультиагентности добавляет `?agent_id=<currentAgentId>`
  ко всем запросам к `/api/agent*`, **кроме** `/list` и `/create` (там агент ещё не
  выбран/создаётся). Если агент не выбран — URL без изменений.
- **`handle402(resp)`** — биллинг-гейты:
  - `subscription_expired` / `subscription_required` → предложение перейти к тарифам;
  - `insufficient_credits` → открыть модалку пополнения (`openCreditsModal`).
- **`currentAgentId`** — выбранный агент; задаётся в `agent-switcher.js`
  (`selectAgent`/`initAgents`), читается через `withAgentId`.

---

## 4. Backend-связки

| Роутер | Префикс | Файл backend |
|--------|---------|--------------|
| Основной API агента | `/api/agent` | `backend/api/agent.py` |
| Telegram-бот агента | `/api/agent/telegram` | `backend/api/agent_telegram.py` |
| Личный Telegram агента | `/api/agent/telegram-account` | `backend/api/agent_telegram_account.py` |
| WhatsApp агента | `/api/agent/whatsapp` | `backend/api/agent_whatsapp.py` |
| База данных (Pinecone) | `/api/agent/knowledge-base` | `backend/api/agent.py` |
| Файлы агента | `/api/agent/files` | `backend/api/agent.py` + `backend/services/agent_media_service.py` |
| Кредиты оркестратора | `/api/credits` | `backend/api/credits.py` |

Регистрация роутеров — в `app.py` (`include_router`).

### Зеркала, которые надо держать синхронными
- **`STAGE_META` / `STAGE_ORDER`** (`core.js`) ↔ `backend/core/pipeline_stages.py`
  — фиксированный набор стадий воронки. Меняешь стадии на бэке — поправь и здесь.
- **`VOICE_META` / `OPENAI_VOICES` / `GEMINI_VOICES` / `YANDEX_VOICES` / `CASCADE_VOICES`**
  (`instructions-voice.js`) ↔ списки голосов в `backend/api/agent.py` (см. комментарий
  в нём: «Доступные голоса по провайдерам (должны совпадать со списками в agent.html)»).
  У Cartesia и Fish списка голосов нет — там текстовое поле с id голоса провайдера;
  `FISH_LATENCY_MODES` ↔ одноимённый список в `backend/models/fish_assistant.py`.
- **`GEMINI_LIVE_VOICE_NAMES`** (голоса Voksy Live Go в `elevenVoiceControlHtml`) — только запасной список
  на время загрузки: `loadVoiceEnginePrices` берёт `gemini_voices` + `gemini_voice_labels` из
  `/api/eleven-assistants/options` и ставит голоса библиотеки Gemini 4 Live (`gemini_library_voices`) первыми.
  До 03.12.2026 список был только вписанный — голоса библиотеки в настройки агента не попадали.

### Внешние зависимости (в `<head>` agent.html)
- `marked` + `dompurify` — рендер markdown в чате (`renderMarkdown` в `core.js`).
  Подключены до скриптов агента, доступны на момент вызова.
- Font Awesome, шрифт Syne.

---

## 5. Как добавлять функциональность

1. **Новая фича в существующем домене** → правь соответствующий файл из таблицы §2.
2. **Новый домен** → создай `agent/<домен>.js`, добавь `<script src>` в `agent.html`
   (перед `init.js`), задокументируй в §2. Состояние домена объявляй в этом файле.
3. **Новая разметка/модалка** → добавляй в `agent.html` (разметка осознанно НЕ
   выносилась в шаблоны — она читаемая и правится по месту).
4. **Новый общий хелпер**, нужный нескольким доменам → в `core.js`.
5. Для inline-обработчиков (`onclick="fn()"`) функция должна быть **глобальной**
   `function fn(){…}` в любом из `agent/*.js` — этого достаточно.

## 6. Чек-лист после правок
- Нет дублей имён `let/const` и функций между файлами.
- `node --check agent/<файл>.js` проходит (или просто проверь в браузере — консоль
  не должна ругаться на `redeclaration`/`is not defined`).
- Открыть `/static/agent.html`, проверить: загрузка дашборда, переключение
  агентов, чат, открытие основных модалок (звонки, контакты, воронка, импорт,
  настройки, telegram), wizard создания.
