# Как звучит сильный продавец по телефону — что говорят исследования (30.11.2026)

Зачем: владелец хочет голос агента «молодой, приятный, энергичный, позитивный, с юмором и эмпатией, прям вау»
на русском и кыргызском. Ниже — что известно о голосе и манере лучших продавцов и операторов, и как это
переложено на голос (описание prompt-to-voice) и на поведение (слой платформы / инструкция).

## 1. Что известно

| Вывод | Источник | Насколько надёжно |
|---|---|---|
| Лучшие продавцы говорят меньше: ≈43 % времени, слушают ≈57 %; >65 % речи продавца — хуже конверсия | Gong Labs, сотни тысяч звонков | данные вендора |
| Лучшие держат одинаковую долю речи и тон и в выигранных, и в проигранных сделках; не становятся более/менее позитивными вслед за клиентом | Gong Labs | данные вендора |
| Лучшие подстраивают темп разговора в первые минуты; низкая энергия и «апатичный» голос, длинные паузы, частая речь — сигналы плохого звонка | Gong, Cogito (MIT) | данные вендора |
| Доверие и доминантность в голосе задаёт **мелодия** (ход высоты во времени), а не средняя высота; у женских голосов доверие зависит от интонационных переходов, не от средней высоты | Ponsot et al., PMC; обзоры | рецензируемые |
| Женский голос чуть выше по высоте звучит теплее; яркий, гладкий (мало «дрожания»), достаточно громкий голос — надёжнее | PMC, диссертация Эссекс | рецензируемые |
| Улыбку слышно: улыбка поднимает форманты, слушатели узнают «улыбающийся голос» даже без лица; форманты причинно влияют на восприятие улыбки | Drahota et al. 2008; Tartter 1980; 2018 | рецензируемые (по телефону отдельно не проверено) |
| Юмор продавца повышает доверие клиента, а через него — продажи; юмор помогает даже с раздражённым клиентом | Baylor (149 пар продавец–клиент), UNSW (537 встреч), обзор JSTP | рецензируемые |
| Лучшие продавцы автосалонов смеялись больше чем в половине звонков; смех оператора — клиенту комфортнее, меньше «мёртвого эфира» | Marchex 6 200 звонков, Cogito 10 000+ | данные вендора |
| Искренняя эмоция («deep acting») — выше удовлетворённость клиента; натянутая («surface acting») — хуже и выгорание | Grandey; мета-анализ Hülsheger & Schewe (95 исследований) | рецензируемые |
| Быстрая речь по телефону звучит как паника; главное — звучать по-человечески и не «усыплять» | практика (Контур, tl;dv) | практика |

Чего не нашли: исследований именно по кыргызской или бишкекской русской продающей речи и по смеху в продажах по
телефону с доказанной причинностью.

## 2. Как это переложено на голос (описание prompt-to-voice)

Звук (`scripts/create_live_voice.py`, «Айжан энергия» `aizhan_joy` / «энергия+» `aizhan_joy2`, на основе
`aizhan_young_ky`, у которой лучше кыргызский):
- **мелодия** — «melodic and expressive, wide natural pitch glides on key words, questions clearly rise, never flat»:
  у KY разброс высоты был 2,25 полутона (на слух — «уставшая»), у Айжан 1 — 3,0;
- **улыбка в голосе** и «bright, smiling top» — улыбку слышно по формантам;
- энергия: «lively vocal effort, present and energetic», темп «medium and lively / medium-fast and bubbly», но
  медленнее на цифрах; тембр остаётся бархатным, «never shrill or childlike»;
- искренность: «enthusiastic, confident and caring», смех «light, natural», без дикторской подачи.

## 3. Как это переложено на поведение (уже есть в слое платформы)

- говорить меньше, чем клиент; 1–2 фразы за ход; рассказ о решении — после одного-двух вопросов;
- юмор и смех к месту, голосом, без ремарок; сочувствие и радость — живые, не по шаблону;
- одна ровная позитивная энергия весь звонок: не падать вслед за раздражённым клиентом, а спокойнее и короче;
- подстраивать темп под клиента; цифры — медленнее и чётко.
Это уже в `LIVE_VOICE_HEAD` / `LIVE_VOICE_RULES` (характер, эмоции, Backchannel / Interruption policy), новых
правил не добавляли.

## Источники
- Gong: https://www.gong.io/blog/talk-to-listen-conversion-ratio , https://www.gong.io/resources/labs/elements-of-effective-sales-conversations/
- Интонация и доверие: https://pmc.ncbi.nlm.nih.gov/articles/PMC5899438 , https://pmc.ncbi.nlm.nih.gov/articles/PMC9242519 , https://repository.essex.ac.uk/41758/1/CMaltezou_PhD_Thesis_corrections_without_highlights.pdf
- Улыбка в голосе: https://sciencedaily.com/releases/2008/01/080111224745.htm , https://www.york.ac.uk/language/ypl/parlay/01/YPL-PARLAY2013-07-Torre.pdf , https://eprints.gla.ac.uk/166418/1/166418.pdf
- Юмор: https://kellercenter.hankamer.baylor.edu/news/story/2019/implementing-humor-real-estate-transactions , https://www.unsw.edu.au/newsroom/news/2016/06/a-funny-thing-happened-on-the-way-to-the-checkout , https://www.doi.org/10.1108/JSTP-09-2014-0187 , https://www.autoremarketing.com/?p=37899 , https://customerthink.com/?p=913259
- Cogito: https://news.mit.edu/2016/startup-cogito-voice-analytics-call-centers-ptsd-0120 , https://www.technologyreview.com/2017/01/31/154294/socially-sensitive-ai-software-coaches-call-center-workers/
- Искренность эмоций: https://www.psychologicalscience.org/news/minds-business/what-service-with-a-smile-means-for-employee-well-being.html , https://cris.maastrichtuniversity.nl/ws/files/74901261/Hulsheger_2011_On_the_costs_and_benefits_of_emotional.pdf
- Практика: https://kontur.ru/articles/6119 , https://tldv.io/ru/blog/power-of-tone-sales/
