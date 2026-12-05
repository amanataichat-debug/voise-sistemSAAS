# Gemini 4 Live (`gemini-4-live`): справочник для Voksy AI

Собрано 03.12.2026 по официальной документации Google (ai.google.dev перенаправляет на aistudio.google.com/docs).
Предыдущая модель: `docs/gemini_live_3_8_reference.md`. Код: `backend/websockets/gemini_client.py`,
`handler_gemini_live.py`, `backend/services/gemini_voices.py`. Тест без сети: `scripts/voice_tests/test_gemini4_live.py`.

## Что это

- Выпущена 02.12.2026, в списке моделей — stable (`gemini-4-live`). Заменяет и `gemini-3.8-live`, и
  `gemini-3.8-live-extended-thinking`. Даты отключения 3.8 Google не назвал.
- Протокол тот же: WebSocket `BidiGenerateContent` v1beta, `setup` → `setupComplete`, `realtimeInput`, `toolResponse`.
- Вход: текст, картинки, звук, видео. Выход: текст и звук (PCM16 24 кГц). Контекст 131 072 токена, ответ до 65 536.
- Цена — как у 3.8 Live: вход звука $0,005/мин, выход $0,018/мин (≈ $0,023/мин; `VOICE_COST_USD_PER_MIN_GEMINI_LIVE`
  оставлен 0,03). Лимиты платного уровня выше.

## Отличия от 3.8 и что мы с ними сделали

| Что | Gemini 4 Live | У нас |
|---|---|---|
| Рассуждения | По желанию: не передавать `thinkingLevel` (= MINIMAL) — первый звук в 3+ раза быстрее 3.8, жизненный цикл `turnComplete` и функции как у 3.8. `LOW / MEDIUM / HIGH` — фоновые рассуждения, функции только `NON_BLOCKING`, `scheduling` и `BLOCKING` дают ошибку, конец задачи — `serverContent.interactionStatus = IDLE`. `thinkingBudget` и `XHIGH` нет. | По умолчанию не передаём (MINIMAL). `GEMINI_4_THINKING_LEVEL=low|medium|high` включает; тогда функции `NON_BLOCKING`, без `scheduling`. `interactionStatus` не разбираем — режим с рассуждениями на звонке не проверен. |
| Язык и акцент голоса | `generationConfig.speechConfig.languageCode` (BCP-47). **Без поля готовые голоса звучат с акцентом en-US, и это перебивает указания акцента в промпте.** | Передаём язык фразы приветствия карточки (`Саламатсызбы…` → `ky`, `Здравствуйте…` → `ru`; нет языка во фразе — язык карточки). Помощник владельца и демо — `ru`. `GEMINI_SPEECH_LANGUAGE` = `auto` / `none` / свой код. Google не принял — повтор без поля. Только у 4 Live (у отката на 3.8 — как было). |
| Языки | Таблица Live API — 99 языков, **кыргызский `ky` есть** (и `ru`, `kk`, `uz`, `tg`, `tk`). Отдельного списка для 4 Live нет. В списке Google Cloud («все модели Live API», 24 языка) кыргызского нет — источники расходятся. Модель сама переключает языки в разговоре; ограничить — в системной инструкции («RESPOND UNMISTAKABLY IN …»). | Коды без региона (`ky`, `ru`) — как в таблице Live API. Принимает ли Google `ky` в `languageCode` — проверить на ключе (`scripts/test_gemini_live.py`). |
| Голоса | Больше 2000 готовых голосов (у 3.8 — 30). Список — `GET /v1beta/voices` (фильтры `language_code`, `region_code`, `accent`, `gender`, `pitch`, `type`, `search`, `page_size` ≤ 1000). У готового голоса `id` — имя диктора, в setup — `prebuiltVoiceConfig.voiceName`. Голоса «по описанию» на 4 Live не работают. Клон голоса по записи — только Paid Tier 3 (`POST /v1beta/voices`, 10–30 с речи + запись согласия; кыргызского среди языков согласия нет, русский есть). | Реестр `gemini_library_voices`: владелец платформы ищет и открывает голоса скриптом `scripts/gemini_voices.py`, кабинет показывает их рядом с 30 классическими (подпись: пол, язык, описание). Голос не принят 4 Live или звонок откатился на 3.8 → классический голос того же рода (жен. — Aoede, муж. — Orus). Кыргызских голосов документация не называет — смотреть `--find --lang ky`. |
| Телефон | Для звука `audio/pcm;rate=8000` у 4 Live детектор речи, настроенный под шумную линию, короткие «да / нет» и перебивания. Поля VAD (`startOfSpeechSensitivity`, `endOfSpeechSensitivity`, `prefixPaddingMs`, `silenceDurationMs`) те же. | Линия оператора уходит в 4 Live 8 кГц (`GEMINI_PHONE_8K`, по умолчанию 1); WhatsApp (16 кГц) и виджет — 16 кГц. Профиль VAD прежний (`GEMINI_VAD_*`) — сверить на слух. |
| Транскрипция | `inputAudioTranscription` / `outputAudioTranscription`; в справочнике API у `AudioTranscriptionConfig` есть `languageCodes` (подсказка, по умолчанию авто) и `customVocabulary` (до 1000 терминов, лучше ≤ 100). | Как раньше: `languageCodes: ["ru","ky"]` (лестница отката снимает при отказе). `customVocabulary` пока не шлём. |
| Прочее | Affective dialog удалён. Proactive audio включён всегда (`false` — ошибка). Proactive video — новое, по умолчанию выкл. `contextUpdate` — сменить `systemInstruction` и `tools` посреди сессии. Сессия без сжатия — 15 мин звука, соединение ~10 мин; `sessionResumption` (ручка 2 ч) и `contextWindowCompression` работают. | Не шлём ни affective dialog, ни proactivity. `contextUpdate` пока не используем (кандидат: закрепить язык разговора, как `live_language` у GPT-Live). Долгие звонки — как у 3.8. |

## Откат и надёжность (gemini_client.connect)

- Карточки, помощник владельца и демо ждут ответа на setup и начинают с `gemini-4-live`.
  Старые Gemini-ассистенты (не карточки) отката не имеют и остаются на `gemini-3.8-live`.
- Отказ setup на 4 Live: про язык голоса — повтор без него; про функции — без функций; непонятный — без языка голоса и
  подсказки языков текста. Второй отказ, отказ голоса или «модели нет» → `gemini-3.8-live` (своя лестница отката).
  Не больше 6 попыток на звонок, строки в «Логи звонка».
- Модель не открылась на ключе → 10 минут (`NEW_MODEL_DOWN_SECONDS`) звонки этого воркера на этом ключе сразу идут на
  3.8. Переподключение посреди разговора этого не учитывает (иначе потерялся бы контекст).
- В «Логи звонка», строка «Сессия начата»: модель, язык и акцент голоса, частота звука линии.

## Как проверить на живом ключе (Render Shell)

```bash
python scripts/test_gemini_live.py --model gemini-4-live --model gemini-3.8-live
python scripts/gemini_voices.py --find --lang ky
python scripts/gemini_voices.py --find --lang ru --gender female
python scripts/gemini_voices.py --sample <ИМЯ> --lang ky
python scripts/gemini_voices.py --sample Aoede Kore <ИМЯ> --lang ky          # несколько голосов → одна страница со всеми записями
python scripts/gemini_voices.py --sample <ИМЯ> --lang ky --codes ky,kk,tr,none  # меняет ли язык голоса произношение
python scripts/gemini_voices.py --sample Aoede Kore --lang ky --prompts ru,ky,accent  # подсказка по-русски / по-кыргызски / + акцент
python scripts/gemini_voices.py --latency Aoede <ИМЯ> --lang ky --rounds 6
python scripts/gemini_voices.py --add <ИМЯ> --title "<подпись>"
```

Первая проба голосов (03.12.2026, одна фраза на кыргызском, `languageCode=ky`). Все шесть голосов сказали фразу
целиком: распознавание (`gpt-transcribe`) вернуло текст почти дословно. Голоса библиотеки (`ru-ru-podcaster-1`,
`ru-ru-concierge-1`, `tr-tr-tutor-1`, `tr-tr-storyteller-1`) начали говорить через 1,07–1,36 с, классические
Aoede и Kore — через 0,62–0,79 с. Это по одному замеру на голос; повторить с `--latency` (несколько реплик подряд,
голоса по кругу) — на звонке это время прибавляется к каждому ответу. Оценка акцента моделью «слуха» (`gpt-audio`)
оказалась неустойчивой: один и тот же голос в разных прогонах был и первым, и последним, так что выбирать на слух.
Вердикт владельца после первой пробы: тембр голосов библиотеки лучше, но по-кыргызски они звучат хуже классических.
Второй раунд: классические голоса на кыргызском, голоса библиотеки с разными `languageCode` (ky / kk / tr / без поля),
все — на русском, и замер задержки. Итог второго раунда (владелец): язык голоса кыргызский у голосов библиотеки не
исправил. Третий раунд — язык самой подсказки: на звонке правило кыргызской речи Gemini (`KYRGYZ_LINE_NOTE`) написано
по-русски; `--prompts ky|accent` проверяет подсказку по-кыргызски и с описанием бишкекского произношения.

Дальше — тест-звонками (решение владельца 03.12.2026: «на самой Воксе сделаем тест, по звонку»):

- **Голоса библиотеки в кабинете без Render Shell.** Четыре голоса первой пробы (`ru-ru-podcaster-1` жен.,
  `ru-ru-concierge-1` муж., `tr-tr-tutor-1` жен., `tr-tr-storyteller-1` муж.) — `gemini_voices.SEED_LIBRARY_VOICES`.
  При старте (`app.ensure_gemini_voice_table` → `seed_library`) ставятся только недостающие строки: голос,
  выключенный `--disable`, снова не включается. Выбор — в «Модели голоса» карточки и агента (движок Voksy Live Go).
- **Правило кыргызской речи по-кыргызски** (`voice_hints.KYRGYZ_SPEECH_RULE_KY`, вычитано): на кыргызской линии
  после правила понимания (`KYRGYZ_LINE_NOTE`, по-русски) — как говорить: эне тил, ө/ү/ң/ы даана, окончания не
  глотать, вопросительная интонация, без русского/английского акцента, бишкекская речь с привычными словами
  («тариф», «клиент»). Только Gemini (3.8 и 4 Live), только линия `ky`. `GEMINI_KY_SPEECH_RULE=ru` — без него
  (сравнить на звонках без деплоя кода). В «Логи звонка», строка «Сессия начата», — «правило кыргызской речи —
  по-кыргызски», если оно было в промпте.

Что слушать на звонках: по-кыргызски и по-русски (акцент, ударения, окончания, переход между языками), короткие
«ооба / жок / да» на шумной линии, перебивания; у голосов библиотеки — паузу перед ответом (первая проба: на 0,4–0,7 с
дольше классических). В «Логи звонка» первая строка показывает модель, голос, язык голоса и правило.

План дальше по этапам (раунды голосов 4–6, язык весь звонок, конец звонка) — `docs/tz_gemini4_voices.md`.

## Источники

- https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-4-live-gemini-4-live-translate/
- https://aistudio.google.com/docs/changelog (02.12.2026)
- https://aistudio.google.com/docs/models/gemini-4-live
- https://aistudio.google.com/docs/live-api/capabilities (языки, голос и язык, транскрипция)
- https://aistudio.google.com/docs/live-api/thinking
- https://aistudio.google.com/docs/live-api/session-management
- https://aistudio.google.com/docs/live-api/tools
- https://aistudio.google.com/docs/live-api/best-practices (8 кГц, VAD, промпт)
- https://aistudio.google.com/api-reference/voices/list-voices.md
- https://aistudio.google.com/docs/voice-replication
- https://aistudio.google.com/docs/pricing, https://aistudio.google.com/docs/rate-limits
- https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/live-api/configure-language-voice
