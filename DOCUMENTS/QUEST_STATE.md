## 🎯 Действующие направления — 11.12.2026

Актуальное распределение пяти направлений и исторических aliases — [WORKSTREAM_COORDINATION.md](WORKSTREAM_COORDINATION.md#текущая-маршрутизация--решения-владельца-11122026). MONOLITH «Монолит и робот» принял SCANNER_ROBOT ([решение](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7604432243)); TRADING_LOGIC «Торговая логика» принял AUDIT/ROBOT_EXIT/GEOMETRY/IMPULSE_RESEARCH ([HANDOFF_ACCEPTED](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7605047538), [scope](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7605102254)). TELEGRAM_UI, ANALYSIS и COORDINATION сохраняют свои области. Прежние распределения ниже — исторические указатели, а не отдельные исполнители; незавершённые owning records и критерии приёмки сохраняются у принимающих направлений.

Активный рейд «Возвращение к жизни» (P0) — по актуальному BACKLOG и [решению владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7624625487). Фактический protected PAPER-вход и приёмку не подменять READY/ALLOW/CI/релизом. Текущие доказательства, блокеры и следующие шаги — в #1077 и owning records; не копировать динамический installed SHA или чужие очереди. Торговые/защитные полномочия и XP не меняются.

**MONOLITH P0 — обязательный алгоритм владельца 29.12.2026:** при восстановлении рейда в любом новом чате читать текущий приоритет BACKLOG, [решение #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-8166601232) и [owning CR](CHANGE_REQUESTS/CR-HISTORICAL-PAPER-ENTRY-PARITY-001.md). Следующий этап — сохранение исторического эталона и первый вертикальный срез импульс → PAPER owner → Admission → заявка. Направление только SIMULATION → PAPER; Reuse First, проверка паритета и сохранности эталона. Полный алгоритм в CR, не дублировать здесь; без автоматического merge/runtime, XP без изменения.

---

## 🏰 Планёрка — 13.12.2026: «Конвейер прибыли»

COORDINATION принял [HANDOFF](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7671878519), [HANDOFF_ACCEPTED](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7671903486). Единая [очередь владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7671826682) и [Result-first](ASSISTANT_RULES/11-result-first.md) — каноническая связь «Кузницы прибыли», Монолита, сквозной автоматизации и «Шоу должно продолжаться». Следующий этап — проверять фактические разрывы и эффект их устранения через существующий #766 и owning records; полный пилот после P0. MONOLITH независимо ведёт P0 и [аудит торгового конвейера](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7671867959); не задерживать и не дублировать. «Расчистка арсенала» сохраняется в очереди #766. Полномочия и XP без изменений.

## 🏰 Планёрка — 28.11.2026: «Расчистка арсенала»

COORDINATION / [#766](https://github.com/svobodaXXI/BybitScanner/issues/766). В [#1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7237199737) опубликовано поручение владельца довести полезные исторические наработки в существующих направлениях. Публикация не доказывает получение/выполнение каждым треком. #1400 merged в main (маршрутизация к stable); #1403 merged в stable (протокол 4.59, явное разрешение через новое сообщение). Продолжать проверку оставшихся исторических PR по доказанным результатам направлений; не закрывать и не удалять ветки автоматически. Основные ветки, runtime и торговые полномочия не менять.

**Исторические указатели восстановления — 01.12.2026 (текущие владельцы по записи выше):** [решение владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7304849307) — IMPULSE_RESEARCH единолично ведёт рейд «Охота за импульсом» #1386, [#1253](https://github.com/svobodaXXI/BybitScanner/issues/1253), [#1254](https://github.com/svobodaXXI/BybitScanner/issues/1254), [миграцию входов всех паттернов](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7305462814), включая интеграцию и PAPER-приёмку. SCANNER_ROBOT — общие контракты, бюджет кампании и X2 клина (#1509); Triangle G4 полностью передан IMPULSE_RESEARCH ([решение](https://github.com/svobodaXXI/BybitScanner/issues/1385#issuecomment-7319976166), [подтверждение](https://github.com/svobodaXXI/BybitScanner/issues/1385#issuecomment-7320432433)): единственный рабочий PR #1539, #1499 — донор, без параллельной разработки; ROBOT_EXIT — выходы/защита.  Актуальные условия и блокеры — owning records и #1077; не возобновлять исторические задачи. MONOLITH — согласованные пакетные релизы; PAPER only, LIVE запрещён.

**Счёт:** 435 XP, уровень 3 «Следопыт клиньев», согласно записи REWARD-BOX-CAMPAIGN-ECONOMICS-20261211 в [реестре наград](QUEST_REWARD_LEDGER.md). Предыдущий канонический итог 410 XP.

---

## ✅ Принятый этап ANALYSIS — 10.12.2026: «Хроника Робота»

[Приёмка владельца #796](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7571481719): штатное обновление и повторное открытие с ярлыка v86b785d3, локальная закрытая LYTEUSDT `te_77d5e1e3547113ffaa211333` (3 входа, 1 выход, net −1.3189 USDT), замороженный план в журнале от первого входа и перемотка до 0/0 исполнений с сокрытием будущих событий. #1673/#1677 приняты в данном scope; +25 XP по записи REWARD-MACHINE-TIME-LYTE-20261210. Исходное Admission и полная цепочка после STOP неизвестны. #1575 принят отдельным этапом 11.12.2026 (см. ниже); не считать весь #796 завершённым. P0 восстановления торговли сохраняет приоритет; без VPS/runtime/LIVE изменений.

---

## ✅ Принятый этап ANALYSIS — 11.12.2026: «Раздельные кампании BOX»

[Приёмка владельца #796](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7605590751), [прямое воспроизведение](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7605552963) и [перемотка](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7605579046): v86b785d3, XRPUSDT 11.09.2026 UTC, третья кампания 14:35 (175/10/2, B=1.3707), вторая 13:55 (167/5/1, B=1.3658), будущие исполнения скрыты. #1575 принят, +25 XP. #1698/#1700 merged и [исторический прогон](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7589336913) завершён отдельным процессом (3 кампании, 16 виртуальных исполнений, 0 остаток); следующий зависимый шаг — согласованный с MONOLITH desktop-релиз исправлений после отдельного разрешения, проверка запуска и ярлыка. OHLC SIMULATION, не доказательство PAPER/реальных fills или прибыльности. #796 целиком открыт; без VPS/runtime/LIVE изменений.

---

## ✅ Принятый этап ANALYSIS — 11.12.2026: «Экономика кампаний BOX»

[Приёмка владельца #796](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7626609184), [историческая финансовая сверка](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7626503315), #1716 merged b78f529d: XRPUSDT 11.09.2026 UTC, три кампании, net −0.184425 / −1.146183 / +3.3246365 USDT; всего +1.9940285 USDT, комиссии 0.35847150, 16 исполнений, 0 остаток, точная сверка, +25 XP. Данные из исходного виртуального счёта, не второй ledger. Отдельный процесс с проверенными blob SHA на v86b785d3; OHLC SIMULATION, не доказательство реальных fills/PAPER или прибыльности. [Ярлык исправлен](https://github.com/svobodaXXI/BybitScanner/issues/796#issuecomment-7606107896), повторный запуск после исправления отдельно. MONOLITH — следующий согласованный desktop-релиз с #1698/#1700/#1716 после разрешения, проверка запуска/ярлыка и штатного отчёта. #796 целиком открыт; без VPS/runtime/LIVE изменений.

---

## 🎯 Активный квест ANALYSIS — 30.11.2026: «Разбор ошибок Робота»

Приоритет владельца [#1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7284349278), [#796](https://github.com/svobodaXXI/BybitScanner/issues/796) / #592: одна фактическая убыточная PAPER-кампания в существующем Симуляторе, exact сигнал → вход → STOP/сопровождение → связанные попытки и причины решений либо явно UNKNOWN. Owner read-only snapshot 2305: 0/30 полных кампаний; snapshot 2306: exact signal и attempt 30/30 (Box 19, MIRROR 9, L-shape 2), реальные STOP-кейсы есть, полная цепочка после STOP пока не доказана. #1485 merged 318712f0 — повторное использование доказанного Box plan→Robot handoff, не установлен по последней квитанции #1212; следующая узкая работа — использовать существующую exact Diary entry proof для MIRROR/L-shape, затем доказать реальную кампанию/границу неизвестности и causal replay. Без нового ledger, подмены D2 полным Robot log, выдуманных решений, изменения торговли или LIVE.

«Единая геометрия» — обязательные зависимости #1439/#1446/#1448/#1449/#1450/#1453/#1458/#1460/#1463/#1469/#1471/#1474/#1475/#1477/#1478 merged. [Desktop release 37f6a7a](https://github.com/svobodaXXI/BybitScanner/releases/tag/desktop-37f6a7a60807410262ecd7561ef9f9ea98dd0a44) опубликован, владелец сообщил об обновлении; точный установленный SHA и общая визуальная приёмка отдельно. Реальный оригинал LRCUSDT и остаток [карты #766](https://github.com/svobodaXXI/BybitScanner/issues/766#issuecomment-7242716801) остаются в очереди; не начинать косметическую работу без влияния на текущий приоритет. [Архитектурный контракт](ARCHITECTURE.md#canonical_geometry_reuse) сохраняется. XP не начислены.

---

## 🎯 Активный квест TELEGRAM_UI — 30.11.2026: «Мобильный трейдер»

Прямое распоряжение владельца: сначала полноценная ручная торговля с телефона в существующем Терминале — BUY/SELL Market, LIMIT create/amend/cancel, меню всех открытых позиций и переходы, закрытие/STOP/TAKE и корректный выбранный счёт. [#930](https://github.com/svobodaXXI/BybitScanner/issues/930#issuecomment-7287940122), [планёрка #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7287940911). #965 merged — защищённый независимый MAIN adapter; #1413 merged — диагностическое сообщение BUY/SELL, не исправление исполнения. Следующий шаг: read-only фактические health/selected account/capabilities/inventory существующего MAIN gateway, затем минимальный доказанный UI/transport delta. Runtime receipt ещё не получена. PAPER Robot и остальные направления сохраняют ownership; ручное MAIN включение и первый реальный ордер требуют отдельной явной authority и защищённой приёмки. Не снимать LIVE guards. XP без доказанного результата нет.

**P0 10.12 — «Возвращение карточек»: принятый ограниченный этап.** [Ответы на команды владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7568910264), [AEONUSDT: свежая карточка с графиком и кнопками](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7569464754), [канонический postcheck](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7569627648) на `bda354a55be2d433a61afb7f7abb12ca46e7f008`, Telegram READY, PAPER_AUTO; автономный VPS VPN #1690 у MONOLITH. Реальная доставка и ответы восстановлены на момент приёмки, долговременная стабильность отдельно. Общий рейд остаётся открыт до первого защищённого автономного PAPER-входа. Награду за общий результат координирует MONOLITH, не дублировать XP. Предложение перестановки Telegram→handoff [#1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7566544954) остаётся без patch до согласования ownership и доказанной необходимости; не перезапускать контур ради оптимизации. Возврат к независимой очереди #930, пока входной P0 у SCANNER_ROBOT/IMPULSE_RESEARCH.

**Отложены:** #1465 — совместное хранение нового PNG технически доказано [MUBARAKUSDT](https://github.com/svobodaXXI/BybitScanner/issues/1465#issuecomment-7287452371); #1488 — точный MIRROR original lookup, [WUSDT root evidence](https://github.com/svobodaXXI/BybitScanner/issues/1465#issuecomment-7287859266), выпуск/приёмка отдельно; #1441 — единый источник MIRROR и порядок заголовка [уточнение владельца](https://github.com/svobodaXXI/BybitScanner/issues/1441#issuecomment-7287827103). Не возобновлять раньше ручного Терминала без команды владельца.

---

## ⏸ Отложенный квест TELEGRAM_UI — 30.11.2026: «Защита от перенасыщения»

[#1465](https://github.com/svobodaXXI/BybitScanner/issues/1465) — read-only baseline; [доказанный контур архива](https://github.com/svobodaXXI/BybitScanner/issues/1465#issuecomment-7279094361), [запрос MONOLITH/SCANNER_ROBOT](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7279095111). PNG source-original/origin/candidate могут содержать одинаковые байты; existing exact-ID/image SHA gate нужен Telegram «К сигналу», MIRROR parent/first-card и frozen geometry API. #796 (последнее решение владельца) запрещает постоянные PNG сделок/отбракованных кандидатов, допускает временный ограниченный кэш; это не разрешение удалять архивы оригинальных сигналов. Сначала фактические объёмы/рост и доказательство идентичности, затем минимальный proposal; без отключения публикации через send_signal (внутри Robot handoff), изменения admission, удаления, SQL или VPS mutations. #1464 M5-only discovery merged, runtime не предполагается. XP без приёмки нет.

**Ожидают подтверждения выпуска и owner UI acceptance:** #1456 «Перепутанные порталы» и #1454 «Имя первоисточника» merged, release handoffs [#1456](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7272635061), [#1454](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7275439392); #1441 «Говорящий график» / #1470 merged, [release handoff](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7278745778). GLMUSDT missing level/fills — ANALYSIS [точный кейс](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7275718865); не создавать второй renderer. Проверять свежие квитанции, не считать выпуск или приёмку доказанными этим checkpoint.

---

## ✅ Принятый этап Редактора — 30.11.2026: «Чистый холст»

[Приёмка владельца #1455](https://github.com/svobodaXXI/BybitScanner/issues/1455#issuecomment-7279874465): «Да, всё работает» после проверки нового сигнала без старой геометрии, перемещения и масштабирования графика. #1462 merged, включён в наблюдаемый Backend SHA 8a103140ddb4f8fcde66d32b92321efca1b81a2d ([#1212](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7279267231)); отдельная frontend receipt не подтверждена. +25 XP за принятый этап. Повторный захват будущего якоря BMTUSDT и восстановление предыдущего черновика — отдельно не проверены; #1455 не закрывать целиком. Архивный квест #1465 отложен по новой команде владельца; активный #930.

---

## ✅ Принятый этап интерфейса Telegram — 29.11.2026: «Верный портал»

Владелец [подтвердил](https://github.com/svobodaXXI/BybitScanner/issues/1311#issuecomment-7254767108), что «Робот» под сигналом теперь открывает Автопилот. Доказанная причина #1311: устаревшая запущенная страница auth-sidecar исключала AUTOPILOT и редиректила на bare /, несмотря на актуальный файл. Изолированный разрешённый restart, PID changed, exact live/source match, anonymous 401, AUTH_POSTCHECK_OK, SSH 0 ([квитанция](https://github.com/svobodaXXI/BybitScanner/issues/1311#issuecomment-7254644614)). Награда +25 XP за принятый ограниченный этап, не за PR/CI. [Fast path](RUNTIME_KNOWN_FAILURE_FAST_PATH.md#telegram-ui--robot-opens-manual-terminal-2026-11-29). Следующее: закрепить read-only postcondition эффективной страницы авторизации в существующем релизном пути; автоматический restart и его полномочия отдельно. #1433 черновики PAUSED; геометрия, скорость и прочие ветки приёмки не закрыты этой квитанцией.

---

## ✅ Завершённый квест интерфейса Telegram — 26.11.2026: «Быстрая статистика»

Владелец подтвердил загрузку «Робот → Статистика → За всё время → Сделки» примерно за 1–2 секунды в Telegram ([приёмка #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7200551057)). PR #1373 установлен в `64a30dea74212a8cc768c723575c0c9f94d1514d`; [PAPER postcheck](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7200123812) VERIFIED_PAPER_READY. Исходный отдельный HTTP-замер 6.928 s, 333 сделки; WEDGE 3.165 s. Однократный индекс кандидатов вместо повторного разбора JSON, exact-ID proof и ambiguity rejection сохранены. После релиза инструментальный HTTP-замер не проводился; сравнимый коэффициент ускорения не заявляется. Новая оптимизация не требуется. Награда: +25 XP (ledger REWARD-FAST-STATISTICS-20261126). Отдельный квест «Молниеносный терминал» #930 остаётся в ожидании диагностики при естественном повторе редкой задержки переключения тикера. Приоритеты остальных направлений не меняются.

---

## 🎯 Активный квест интерфейса Telegram — 22.11.2026: «Монеты в игре»

Решение владельца: после исправления сохранения Редактора [#1256](https://github.com/svobodaXXI/BybitScanner/pull/1256) (код merged `f717b7c90075`, релиз/приёмка отдельно) — информационная кнопка «Рынок» и одна карточка Bybit USDT perpetual. [Задача #1255](https://github.com/svobodaXXI/BybitScanner/issues/1255), [PR #1260](https://github.com/svobodaXXI/BybitScanner/pull/1260) — текущая разработка, без доказанной приёмки. Следующий квест по прямой команде владельца: «Возвращение MIRROR в Редактор», [наблюдение #606](https://github.com/svobodaXXI/BybitScanner/issues/606#issuecomment-7076435360), точная причина неизвестна, исследовать цепочку идентичности/архива; связанный #1157 только при подтверждении репоста. Не менять торговлю, runtime, VPS; merge/release отдельно. XP не начислен. Остальные направления и их приоритеты не изменены.

---

## 🎯 Активный квест MONOLITH — 29.11.2026: «Шоу должно продолжаться»

**Задача:** [#1291](https://github.com/svobodaXXI/BybitScanner/issues/1291). Историческое распределение до 11.12.2026 заменено текущей маршрутизацией выше: MONOLITH — общий контур, Admission, VPS Manager и защищённый lifecycle/recovery/релиз; TRADING_LOGIC — семантика стратегий и геометрия; интерфейс — TELEGRAM_UI, анализ — ANALYSIS. Чужие задачи не перехватывать.

**Активный аварийный рейд 08.12 — «Возвращение к жизни».** [Приказ владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7498540618), [критерий окончания](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7498596777): первые фактические автономные защищённые PAPER-входы. [Текущий блокер](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7499306034): 46 APPROVED, 0 входов и 0 entry LIMIT за полный час после установки #1655. [Граница](https://github.com/svobodaXXI/BybitScanner/pull/1638#issuecomment-7499191639): #1638/#1645 требуют производственной интеграции у владельцев входного контура; MONOLITH — точный релиз и postcheck. Не повторять STOP/START или срезы без новой необходимости. #1656 merged, ожидает необходимого пакетного релиза. XP нет.

**Предыдущий подквест 06.12 — «Самостоятельные паттерны».** [Решение владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7456521659): полностью выключить обнаружение MIRROR Сканером и новые сделки MIRROR, MIRROR_RETEST, связанные Wedge–Box комплексы; сохранить код, историю, все самостоятельные импульсные стратегии, STOP/TAKE и защиту имеющихся позиций. [Точка возобновления MIRROR](https://github.com/svobodaXXI/BybitScanner/issues/1291#issuecomment-7456330494). MONOLITH ведёт согласованный OFF rollout, [узкая граница](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7456579509); независимые входы остаются у SCANNER_ROBOT/IMPULSE_RESEARCH. Следующий результат: проверенный полный OFF в фактическом PAPER процессе после защищённого релиза, затем восстановление активности самостоятельных паттернов. Не считать шаблон env или CI доказательством VPS OFF. XP нет.

**Предыдущий подквест 04.12 — «Бесперебойная торговля».** [Решение владельца](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7407343674). #1606/#1608 merged, установлены в `f02a5ebce575500b90fad91c9d8eed318a18cf44`; исходный update-and-start FAILED после установки на Editor_Robot_reconcile_preflight_unproven (PAPER START not attempted). [Граница](https://github.com/svobodaXXI/BybitScanner/issues/1291#issuecomment-7413481974); [квитанция восстановления](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7414553021): отдельный разрешённый START UUID `15096a9a746a4586979d17f09823292f` FINISHED_OK/VERIFIED_PAPER_READY, PIN MATCHED. Исторический точный блокирующий предикат неизвестен; штатный STOPPED route и incident reconcile ошибочно смешивались. [Владелец разрешил адресную правку и перешёл на ноутбук](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7417084692). STOPPED → ограниченное read-only ожидание чистого состояния → существующий защищённый START, без повторного POST, STOP или reconcile; неизвестное/нечистое состояние блокирует. CI, отдельный merge/release и реальный postcheck ещё требуются. Следующий подквест «Повышение торговой активности»: SCANNER_ROBOT/IMPULSE_RESEARCH владеют Admission и входами, MONOLITH только lifecycle и host evidence. XP без доказанного результата не начислять.

**Технический результат «Призрак закрытой сделки»:** #1435 merged; штатный пакет #1435 + #1434 установлен с UUID `8a0951ef91ba438d82af0c54390b4145`, SHA `6099cd03f7acde086c19a01e8891977bbf6d4818`, FINISHED_OK / VERIFIED_PAPER_READY, pin MATCHED. Карантин доказанно закрытой аварийной сделки исчез без ручного SQL. [Квитанция #1291](https://github.com/svobodaXXI/BybitScanner/issues/1291#issuecomment-7254535924); [операционная проверка #1291](https://github.com/svobodaXXI/BybitScanner/issues/1291#issuecomment-7254884562): ROBOT_OPEN=5, QUARANTINE={}, пять MIRROR LONG с confirmed_active STOP/TAKE и без pending protection command. [Независимый #1212](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7254727933). Это технически доказанное восстановление торговли; формальная приёмка владельца и награда отдельно. Не повторять START/Close All.

**Правило работы:** #1393 merged `7688fc3ee81b49cd3bb05457e88e611f5fbda858` — прямая команда прежде делегирования (AGENTS → ASSISTANT_PROTOCOL §7.0), правило сохраняется в установленном контуре. При необходимости релиза — отдельно разрешённое защищённое ручное закрытие, не ожидание естественного STOP/TAKE. Рабочий PowerShell SSH с ПК подтверждён в этом инциденте; реестр подключения сохраняет authority.

**Следующий зависимый результат — «Упреждение неизвестных блокеров»:** [очередь владельца #1291](https://github.com/svobodaXXI/BybitScanner/issues/1291#issuecomment-7245434202). Первый наблюдаемый пробел: >30k решений Admission мешали ограниченной диагностике причин отсутствия сделок. Добавить account/time-indexed read-only summary с лимитом, временным интервалом, свежестью и явным признаком усечения, без полного facts_json, без использования выборки в Admission и без публикации финансовых деталей. Следующий шаг после CI/отдельно разрешённого пакета — проверить на реальном журнале и различать отсутствие свежих решений, нормальные WAIT/REJECT и технический блокер. #1424/#1427/#1431 уже в установленном пакете; повторно не реализовывать. Независимость A/B при UNKNOWN/non-FLAT остаётся недоказанной. PAPER only; LIVE запрещён. Никаких runtime mutations и новых XP до соответствующего результата/приёмки.

---

## ⏸️ Предыдущий квест MONOLITH — 22.11.2026: «Единый запуск PAPER»

**Приоритет владельца:** рабочая PAPER-торговля выше разработки автоматизации. Не останавливать торговлю ради разработки. Штатный START должен поднимать все компоненты и сохранять явно разрешённые параметры импульса совместно, без отдельной постоянной процедуры. LIVE запрещён.

**Доказанный результат:** точный релиз `4234423a602d32e8f6a5f2e2df05ec31926124d3` установлен, UPDATE UUID `75a0ea3530d641af9af63700462e0f2c` завершён FINISHED_OK / VERIFIED_EDITOR_ONLY ([receipt](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7074902093)). Разовый owner STOP `a50a3f883c87448d902de4621f473734` FINISHED_OK; два PAPER impulse opt-in присвоены 1. Первый START `c5a09b839eaa41c8b83f78d6ed5a4ba6` завершился с Unreachable до запуска служб. После штатного EDITOR_ONLY resume, START `78db58967efe40219795d935f67fb044` FINISHED_OK; [наблюдение VPS](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7075053503) 05:58:28 UTC подтверждает ROBOT_RUNNING/READY, SCANNER_RUNNING, PAPER_AUTO, Telegram READY. Фактические новые импульсные сделки ещё не доказаны; независимая owner acceptance сохраняется.

**Следующий результат:** [#1247](https://github.com/svobodaXXI/BybitScanner/pull/1247) — устранение исключения START на остановленном Backend с использованием существующих строгих resume gates; CI, отдельное разрешение merge, установка только в следующем согласованном релизе. Уже включённые параметры не сбрасывать. Не повторять STOP из-за недоступности HTTP. Автоматизация owner UPDATE отложена; незавершённая разработка сохранена в ветке `monolith/owner-update-grant`, вне stable. Подписанный диагностический мост остаётся OBSERVATION_ONLY, RISK-MONOLITH-01 открыт. XP и новая торговая приёмка не заявлены.

---

## ⏸️ Предыдущий квест MONOLITH — 22.11.2026: «Релиз одним разрешением»

**Доказанный этап «Двусторонний мост»:** действующий подписанный read-only roundtrip GitHub → VPS → GitHub с исходными независимыми Ed25519 ключами, сохранённый при штатном UPDATE #1236. [Первый ответ](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7072864926), [ответ после обновления](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7073392582): exact SHA `820d5a2dd5538aac680af13fe75afadb812024ce`, 28 секунд, подписи, digest/ID/audience/TTL проверены. Владелец передал только команду UPDATE с UUID `c0da73a246bb4ae8a88e9dfc84f13a29`; ручной repin не потребовался. [Checkpoint #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7073397471). Отчёт не заменяет доказательство FINISHED_OK и полный canonical postcheck конкретной операции.

**Технически доказанный этап 01.12.2026 — подписанный исход owner-операции:** #1237/#1250 уже работают. Для установленного SHA `b069c3303c662d04bdb19878161fb84816c2b596` самостоятельно через существующий issuer получен [запрос](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7305657231) → [ответ](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7305660198) за 41 секунду, UUID `7e41b0c932fd48a1b624af098e537d21`, `update-and-start`, FINISHED_OK/success/0/VERIFIED_PAPER_READY, authority OBSERVATION_ONLY. Обе Ed25519 подписи и SHA-256 запроса независимо проверены; [checkpoint #1291](https://github.com/svobodaXXI/BybitScanner/issues/1291#issuecomment-7305685404). Ручная передача статуса для этой операции не понадобилась. Не повторять разработку owner_status, не переносить все stable commits в доверенный issuer; текущий формат запросов совместим. Наблюдение не даёт полномочий на запуск релиза. Следующий шаг при очередном отдельно разрешённом пакетном UPDATE — использовать существующий signed postcheck для точного UUID, не требовать промежуточную ручную проверку без реального блокера. RISK-MONOLITH-01 остаётся OPEN, формальная приёмка и XP отдельно; PAPER only. Контракт: [CR-MONOLITH-GITHUB-DIAGNOSTIC-001](CHANGE_REQUESTS/CR-MONOLITH-GITHUB-DIAGNOSTIC-001.md).

---

## ⏸️ Предыдущий квест MONOLITH — 22.11.2026: «Релиз одним разрешением»

**Приоритет владельца:** экономия времени через сквозную автоматизацию и отказоустойчивость, без ручной передачи промежуточных VPS диагностик. MONOLITH вновь координирует единые пакетные релизы; торговая логика остаётся у SCANNER_ROBOT, анализ и Симулятор — у ANALYSIS.

**Доказанный результат / достижение «Прямой канал»:** установлен exact stable `341152bdc585e1bce198b17fd8e2c417002035f4`, UPDATE FINISHED_OK, POSTCHECK=VERIFIED_EDITOR_ONLY. Реальная автоматическая публикация в [#1212](https://github.com/svobodaXXI/BybitScanner/issues/1212#issuecomment-7071490473) подтверждена 22.11.2026 00:21:06 UTC; только наблюдение, не торговая authority. Пакетный релиз технически подтверждён, автономный цикл ещё не принят. XP за код/CI не начислять.

**Следующий узкий шаг:** исправить доказанный класс отказа, при котором начальная read-only проверка идентичности Backend не проходит, но прежний STOP intent уже блокирует все последующие релизы. Перенести sealing к первой мутации внутри существующего канонического STOP; ограниченная read-only re-probe до intent, неизвестный исход после sealing никогда не повторять. Сохранить старые protected receipts и recovery gates. Далее — внутренняя фазовая recovery и автоматический отчёт о результате операции; никаких новых trade writers или выполнения команд через публичный GitHub. Реальные merge/deploy/start — только по отдельным полномочиям; LIVE запрещён.

---

## 🎯 Активный квест Scanner/Robot — 18.11.2026: «Робот без ручной передачи и честный итог»

**Новое распоряжение владельца:** перед следующим релизом кнопка «🤖 Робот» под **любой владельческой Telegram-карточкой сигнала** должна открывать вкладку «Автопилот» в защищённом Терминале вместо ручной передачи/одобрения кандидата. Автоматический Scanner→Robot pipeline сохраняется и не меняется. В карточках закрытых сделок — только **Итог: net USDT (net%) (комиссия: полная сумма USDT)**, без отдельной строки «Выход» и подписей gross/«до комиссий»/«после комиссий». При отсутствии подтверждённой комиссии не выдавать gross за net.

**Текущая реализация:** [Draft PR #1158](https://github.com/svobodaXXI/BybitScanner/pull/1158), отдельная ветка; требует CI, review и последующего отдельного разрешения на merge; VPS/PAPER/торговые разрешения не менять. Предыдущий [#1154](https://github.com/svobodaXXI/BybitScanner/pull/1154) о хранении исходных сигналов уже merged в stable SHA `303f24f9be8fe15f438734312e409bb09a15baba`, но ещё не доказан установленным на VPS.

**Следующая очередь:** [#1157](https://github.com/svobodaXXI/BybitScanner/issues/1157) — дублированная карточка должна наследовать оригинальные кнопки и неизменяемую исходную геометрию, открываемую и редактируемую в Редакторе. Задача зарегистрирована, **не начата**; никакой подмены текущими свечами. После устранения Telegram-проблем возобновить «Охоту за импульсом» по существующей очереди. XP за PR/CI/merge не начислять.

---

## 🎯 Активный квест Scanner/Robot — 18.11.2026: «Возвращение потерянных сигналов»

**Приоритет владельца:** сначала устранить ошибку Telegram «↩️ К сигналу» по реальным кандидатам (пример: KLACUSDT), и лишь после этого вернуться к «Охоте за импульсом». В `telegram_monitoring.py` callback разрешает точный candidate ID, но при отсутствии `signal_archive` исходная карточка не может быть повторно отправлена; живые свечи/чужой сигнал не подставлять.

**Текущий этап:** [Draft PR #1154](https://github.com/svobodaXXI/BybitScanner/pull/1154) устраняет выявленный в коде риск: архив по умолчанию направляется из каталога релиза в общий writable systemd `STATE_DIRECTORY/signal_archive` с exact-ID/SHA-256 проверкой и чтением старого каталога. Историческая причина KLACUSDT на VPS пока не доказана; физически отсутствующий оригинал не восстанавливается. Требуются адресная CI-проверка и отдельные разрешения владельца на merge / MONOLITH release / реальную Telegram-приёмку. Сервисов, PAPER DB, Robot, Scanner, торговли и LIVE не меняли. XP и достижения не начислять.

---

## ⏸️ Предыдущий квест Scanner/Robot — 17.11.2026: «Охота за импульсом» (пауза по команде владельца)

**Приоритет владельца:** интегрировать доказанные причинные компоненты стратегии из исследовательского Draft [#1025](https://github.com/svobodaXXI/BybitScanner/pull/1025) в существующий Scanner → durable candidate → canonical Admission/risk → Robot LIMIT → STOP/TAKE → Diary, не переносить весь Симулятор и не создавать второй торговый движок. Первый узкий GitHub Draft [#1103](https://github.com/svobodaXXI/BybitScanner/pull/1103): общее pure-Python ядро такер-потока/сигнала/защищённого входа и адресные тесты; без подключения реального Scanner-producer и без полномочий на торговлю. Следующие необходимые границы: source-complete publicTrade ingress с causal/reconnect proof → неисполняющее наблюдение Scanner → отдельно проверяемый защищённый Robot owner путь. Отрицательная независимая проверка Impulse #1025 (11/12 убыточных окон) не позволяет утверждать прибыльность или включать PAPER_AUTO. Merge/deploy/start только с отдельными разрешениями владельца; LIVE запрещён.

**Подквест «Честный безубыток» — исследовательский A/B на паузе по команде владельца.** Исполнительная Wedge 25% при +2R → fee-aware tighten-only STOP с восстановлением после restart объединена в stable (#1093, #1095), **DEFAULT_OFF**, PAPER-приёмка и реальная эффективность не подтверждены. Через ноутбук получены точные episode-facts/Wedge-lineage HTTP 200 по пяти исходным Wedge STOP эпизодам при PAPER source_revision 559; baseline net −7,092827526 USDT. Владелец сохранил локально `%LOCALAPPDATA%\BybitScanner\Evidence\wedge-five-20261117-002920.json`, сообщил SHA-256 `6A556CA402C1290AE953E3EA742C3BA7167B566177FE093739630A44C5F981DF`. Исторические M1, +2R и контрфактические комиссии/исполнения ещё не сопоставлены; PR #1048 DATA_INSUFFICIENT, A/B в очереди. Подробный checkpoint: [планёрка #1077](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-6930324891). XP/достижений за код, CI или историческую выборку нет.

---

## 🏆 Победа «Восстановление PAPER» — 2026-11-01 (по отчёту Codex)

Итог: **RECOVERED**. Stable/installed SHA `86fda079cebb1139c2dd3b1e48990d5c8212f79a`; неизменная PAPER DB identity `e0cbafb1…ff0ad`, integrity OK; BUSDT STOP obligation **RESOLVED**, 6 executions и fingerprint неизменны; 0 незавершённых obligations, LIMIT, Market. Backend/Telegram active и ready; Robot `ROBOT_RUNNING / READY`; Scanner RUNNING; Autopilot PAPER_AUTO; Admission READY; protection HEALTHY. Появилась **новая** PAPER LONG AIOUSDT qty 8100 с coverage EXPOSURE — НЕ FLAT, НЕ завершённый цикл и не доказанный net PnL. LIVE не затронут. Не останавливать работающий PAPER runtime ради документации. Фактическая история ошибок, recovery runbook и остаточные defect-задачи: [PAPER_VPS_RECOVERY_POSTMORTEM_20261101.md](PAPER_VPS_RECOVERY_POSTMORTEM_20261101.md). Этот раздел имеет приоритет над устаревшими BLOCKED-снимками ниже.

## 🏰 Босс «HTTP при захваченном SQLite writer barrier» — 2026-11-01

Последний разрешённый VPS recovery: target `7be65c806f2b3fbe0416ee438af4fd9f2cea77c1`; официальный FLAT gate подтвердил `FLAT_RECOVERY_EVIDENCE_PROVEN_ONLY`, согласованная резервная копия PAPER DB создана, integrity OK. Исключительный переход **BLOCKED до сигнала**: повторный API snapshot внутри `BEGIN IMMEDIATE` завис на `tools.runtime_intent.Unreachable: timed out`. Старый backend жив PID=500879/starttime=52729568, port=8765; installed marker `d345411c`; DB identity `e0cbafb1…ff0ad`; все позиции FLAT/0; BUSDT единственная STOP obligation DISPATCHING, executions 6 и fingerprint неизменен; Scanner STOPPED; Autopilot OFF; Robot RECONCILIATION_REQUIRED; Telegram active; Admission false; защита healthy с прежними BUSDT/AUSDT/KMNOUSDT ролями. **Сигнал не отправлен; release не переключён; reconcile/торговые команды/SQL-изменения не выполнялись.**

Узкий дефект: `get_snapshots()` под SQLite writer reservation вызывает HTTP backend, который для обработки запроса может ждать writer slot. Исправление в PR #739: повторный HTTP снимок перед `BEGIN IMMEDIATE`, затем внутри барьера исключительно проверка durable DB и фиксированной идентичности процесса; при изменениях, несоответствии или неизвестности — BLOCKED, без сигналов. Тесты проверяют отсутствие HTTP внутри барьера и запрет сигнала при изменении coverage. Это не подтверждает реальный переход; новый merge и runtime approval потребуются по контракту. LIVE запрещён; XP нет.

---

## 🏰 Босс «Неверифицированный SHA старого PAPER backend» — 2026-11-01

Последний READ-ONLY отчёт Codex VPS: официальный `FLAT_RECOVERY_EVIDENCE_PROVEN_ONLY` PASS, все позиции FLAT/0; BUSDT единственная `DISPATCHING` obligation; armed AUSDT/KMNOUSDT без APPROVED/OPEN кандидатов. Но `BYBITSCANNER_BUILD_SHA` у реально работающего PID `500879` UNSET, `/api/health.build_sha=""`; исполняемый Git SHA строго не подтверждён. Независимо доказаны PID=listener `127.0.0.1:8765`, systemd unit/cgroup, Python module, /proc start tick `52729568` (31 Oct 15:50:21.680 MSK), process_instance_id `367ef560-cd92-4dc2-8029-0b56a3540428`, PAPER DB identity `e0cbafb1…ff0ad`, integrity OK, marker `d345411c` датируется раньше старта; .git отсутствует, исходный tree digest `777f36628b737e42d9a7de042c5ccf366083bea309c1b423d5ea3656677ca1f8`. Marker и mtime **не** считаются доказательством SHA. Никаких сигналов, deploy, SQL-изменений или запуска торговли.

PR #738 предлагает отдельную крайне узкую аттестацию только **этого единственного unversioned процесса** по строго известным PID/start tick/process_instance_id, UNSET окружению SHA, точному локальному LISTEN fd и systemd provenance, при сохранении всех FLAT/DB/cover gates и однократного pidfd SIGINT. Обычная аттестация SHA остаётся строгой; legacy режим **не доказывает commit** и требует явной owner runtime authority после merge + нового preflight. Не подменять неизвестное доказанным. LIVE запрещён; XP нет.

---

## 🏰 Босс защиты ENTRY_PENDING — 2026-11-01

Новый фактический VPS отчёт Codex: официальный FLAT Recovery Gate на неизменённом backend `d345411c` ответил `BLOCKED: protection_not_quiescent`. Причина: `BUSDT: OBLIGATION`, `AUSDT: ENTRY_PENDING`, `KMNOUSDT: ENTRY_PENDING`; armed `AUSDT,KMNOUSDT`. При этом позиции FLAT/0, Scanner STOPPED, Autopilot OFF, Robot RECONCILIATION_REQUIRED, BUSDT obligation DISPATCHING; backend PID 500879 и Telegram активны, DB identity та же, integrity OK. **SIGINT не отправлялся, release не переключён, DB не менялась.**

PR #737 вводит узкую проверку именно этих трёх ролей при обязательном отсутствии open exposure, LIMIT, unfinished commands и незавершённого/APPROVED кандидата на вооружённых символах; BUSDT STOP должен совпасть с immutable execution. При неизвестном символе, другой роли или двусмысленных доказательствах переход BLOCKED. Перед сигналом повторно считывается protection под SQLite writer barrier. Это не доказывает безопасность конкретного VPS и **не разрешает** повторить исключительное завершение по старому разрешению: нужна CI и отдельная санкция на изменённый контракт после проверки фактов. LIVE запрещён; XP не начислять.

---

## 🏰 CURRENT VPS BLOCKER — 2026-11-01 — FLAT proven, old backend cannot safe-stop

Owner-supplied bounded Codex VPS outcome (later than earlier Close-All HTTP 503): **all PAPER positions FLAT/0 including VIRTUALUSDT**; active LIMIT 0, unfinished Market 0. BUSDT historical STOP execution exists but obligation stays `DISPATCHING`; Robot `ROBOT_RUNNING/RECONCILIATION_REQUIRED`, Scanner `SCANNER_STOPPED`, Autopilot `OFF`, Telegram/backend active, protection `healthy=true`, PAPER DB identity `e0cbafb1c172b65f2db3a2c7cef2636b4164a4b1a229bd183bd907e7984ff0ad`, integrity OK, installed `d345411c`. Canonical safe-stop stopped Scanner then rejected at mandatory reconcile (no retry); target stable not deployed. **VIRTUAL exit fill/fee/reason/realized economics were not provided, so do not invent them.**

In GitHub, PR #736 develops a strict READ-ONLY FLAT/BUSDT evidence gate plus a separate exceptional, exact-systemd-PID, pidfd-pinned one-SIGINT Linux lifecycle handoff protected by SQLite writer reservation. It **does not** alter the canonical stop, repair obligations, deploy a release or authorize a signal. This is not deployed and must not run without passing exact-head CI plus separate owner authority, fresh VPS FLAT/identity re-proof, and a bounded release/rollback plan. After a safe release switch, resolve BUSDT only via canonical corrected reconciliation, then prove Robot, protection and accounting. No LIVE, raw Market, manual SQLite mutation, broad kill, or automatic retry. No XP for PR/CI.

---

## 🏰 Подтверждённый отказ Close-All — 2026-11-01

**FACT (Codex VPS execution report):** выполнен ровно один авторизованный `POST /api/close-all` с `client_action_id=owner-close-all-c5f147d827cc43b79af139246b3e58bc`: HTTP **503** `{"ok":false,"error":"paper_close_all_unavailable"}`. Traceback: `ImmutableExecutionConflict: Robot trade already closed with different evidence` при попытке обработать BUSDT STOP obligation. Повторного вызова или Market для VIRTUAL не было. На итоговом срезе VIRTUALUSDT SHORT 422 @ 0.5924 **OPEN**, STOP/TAKE coverage `healthy/EXPOSURE`; BUSDT **FLAT/0** с исполненным STOP и `DISPATCHING` obligation; Robot `RECONCILIATION_REQUIRED`, Admission закрыт; Autopilot **OFF**, reason=`paper_close_all` (реальный побочный эффект preflight); active LIMIT и unfinished Market — 0, backend/Telegram действуют, PAPER DB identity `e0cbafb1c172b65f2db3a2c7cef2636b4164a4b1a229bd183bd907e7984ff0ad`, integrity OK, LIVE не использовался. Realized Net до VIRTUAL exit: −19.583020335 USDT.

**Safety boundary:** известный Close-All на старом VPS повторять бесполезно; нельзя подменять его `/api/full-close`, сырым Market, ручным SQL или перезапуском backend под экспозицией. Исправление #731 уже в stable, но его установка при открытой локально защищаемой позиции не имеет подтверждённого безопасного механизма непрерывности защиты. Ближайший реальный переход: штатный STOP/TAKE VIRTUAL и подтверждённый FLAT → безопасная установка release → один reconcile BUSDT; либо отдельно доказанный, специально авторизованный защищённый exit-only/upgrade mechanism, не отключающий STOP/TAKE. **Ни один не выполнен.** Исходная команда владельца закрыть все позиции остаётся невыполненной. Без XP/достижений.

---

## 🏰 Активный квест — 2026-11-01 — PAPER Close-All и восстановление BUSDT

**Последняя команда владельца:** закрыть все PAPER-позиции, затем зафиксировать новые блокеры и причины убыточности. **Закрытие НЕ ПОДТВЕРЖДЕНО:** результат выполнения Codex после команды отсутствует. Последний read-only срез 2026-11-01 00:00:33 MSK: VIRTUALUSDT SHORT 422 protected, BUSDT STOP execution подтверждён / Flat, obligation DISPATCHING, Robot RECONCILIATION_REQUIRED, Admission false; старый VPS release `d345411c`. #730/#731 объединены в stable `a95a847f`, но VPS не обновлялся. Основной новый босс: штатный `/api/close-all` на установленном коде сначала спотыкается о BUSDT STOP/TAKE immutable conflict; Robot close-all запрещён из REQUIRED. Не обходить Market/SQL и не останавливать защиту. Следующий результат: **фактически доказанный FLAT/0 либо точный отказ** по разрешённой Close-All операции, затем разрешённый безопасный деплой/reconcile. Loss review: 26 циклов, 2 wins/24 losses, realized net −19.583020335 USDT (до окончательного закрытия VIRTUAL). Подробности и приоритеты — `DOCUMENTS/PAPER_VPS_BLOCKERS_LOSS_REVIEW_20261101.md`, текущий индекс — верх `DOCUMENTS/BACKLOG.md`. Старую очередь сохранять, XP не начислять без проверенного исхода.

---

## 🏰 Пауза активного квеста — 2026-10-31 — все незавершённые задачи в очереди

Последняя команда владельца: **«все, незавершенные задачи поставь в очередь»**. Разработка и развёртывание приостановлены; список задач, доказательства, зависимости и очередность сохранены **в самом верху `DOCUMENTS/BACKLOG.md`**, раздел `OWNER QUEUE — 2026-10-31 — CURRENT UNFINISHED WORK`. В первую очередь: единая Telegram-карточка #726 (OPEN, CI PASS), аннулирование старого MIRROR-луча новым подтверждённым заколом #728 (OPEN, проверка последнего head была в процессе), вертикальная читаемость графиков #727 (OPEN, позиционная CI FAIL), проверка источников реальных входов ALCH/RAYDIUM/KMNO, автоматическая доставка графиков, полный цикл реальных перезаходов и guarded VPS acceptance. #724 и #725 уже merged, VPS-acceptance не доказана. ChatGPT отвечает за GitHub-разработку; Codex только VPS-операции. Не объединять PR и не менять VPS без отдельного разрешения; LIVE запрещён. XP не начислять.

---

## Проверенное достижение сети — 2026-10-30 — Telegram Gateway

Историческое доказательство 30.10.2026: PAPER VPS на `d1329214`, БД integrity OK, позиции FLAT/synced, pending/obligations 0, торговые сервисы остановлены; подтверждены GET `/health`, получение текста и PNG. Inline/callback и полный Scanner/PAPER E2E этим не доказаны. Тогдашний отказ от ротации попавшего на скриншот секрета остаётся историческим открытым риском до отдельного подтверждения. **Старый маршрут через Vercel отменён PR #964 от 09.11.2026; владелец подтвердил NO VERCEL 19.11.2026.** Действующий маршрут и восстановление: [Cloudflare direct Gateway](../deploy/telegram_gateway/README.md). [Отчёт 30.10](TELEGRAM_CLOUDFLARE_VPS_PROVEN_ROUTE_20261030.md) — только архив, не инструкция. Текущая доступность и доставка требуют отдельной проверки. XP не начислять за сеть/документы.

---

## 🏰 Очередь текущего квеста — 2026-10-30 — обратная связь владельца

Приоритет по текущей команде владельца: **P0 восстановить полноценную доставку обычных сигналов Scanner с графиками на VPS**, затем завершить **короткие MIRROR-карточки (одна первая на кампанию), карточки фактических открытий/закрытий и повторных входов с графиками и маркерами, нумерацию перезаходов №1/№2 для всех паттернов, точную кнопку «К сигналу»**. Подробные задачи, критерии и границы — в начале `DOCUMENTS/BACKLOG.md`, раздел `CURRENT OWNER FEEDBACK QUEUE — 2026-10-30`. Не путать текстовые MIRROR-наблюдения с реальными заполненными сделками.

#695 и #696 merged, #697 — незавершённая GitHub-разработка без VPS-приёмки. Активный PAPER runtime не менять без разрешения; LIVE запрещён. XP за документацию, CI и PR нет.

---

## 🏰 Активный квест — 2026-10-27 — «Единый PAPER-контур»

Команда владельца: задокументировать план автономного согласованного контура и начать
только внутренние рефакторинги **без изменения поведения торговых стратегий,
внешних интерфейсов, Telegram-кнопок и API**. Авторитет:
`DOCUMENTS/PAPER_CONTOUR_INTERNAL_CONSOLIDATION_PLAN_20261027.md`.
Доставка через GitHub PR; ни merge, ни VPS-обновление не разрешены этой командой.

Первая граница: единый приватный HTTP-транспорт существующих Robot-команд в
`telegram_review.py`, сохранение точных ответов и ошибок, targeted CI.
Дальнейшие функции идемпотентного закрытия и восстановления требуют отдельного
scope и тестов (#649, #646), не выдавать проектный план за реализованную защиту.
На VPS последними наблюдались три PAPER SHORT (FILUSDT, MELANIAUSDT, SPXUSDT);
`close-all-now` вернул `not_found`; факт закрытия и причина не доказаны.
Runtime/DB/позиции не трогать, LIVE запрещён.

Пауза MIRROR: #648 смержен как `4abb79cf`, VPS ещё не обновлён; после
безопасного контура вернуться к реальному PAPER E2E, затем Wedge #592.
XP/ачивок за код/тесты/документы нет.

---

## Активный квест — 2026-10-25 — MIRROR → PAPER

Цель владельца: MIRROR торгует в PAPER через существующие Autopilot, Admission и
PAPER Robot — без второго робота и без LIVE.

Итог дня:
- Объединены #619 (универсальное наблюдение MIRROR), #620 (кандидаты MIRROR
  Scanner открывают кампании для Box-попыток), #621 (сверка после отключения
  питания: OPEN Box-сделка AXISUSDT), #615 (комиссии входа и выхода в сделке),
  #622 (самостоятельный MIRROR-вход, по умолчанию OFF). Stable HEAD `3fe700ed`.
- Проверено на объединённом HEAD (изолированная тестовая БД): 310 тестов и
  сквозной тест самостоятельного MIRROR — сигнал → Autopilot → Admission → R0 →
  LIMIT → STOP/TAKE → TAKE → Net PnL +11.33547 USDT, без повторов после рестарта.
- Подтверждение входа реализовано только Engulfing (5m и 1m независимо).
  Pin Bar, Double Top/Bottom, каналы, Wedge/Triangle/L-shape как подтверждения
  и наклонные уровни не реализованы.
- PAPER в работе: после отключения питания 24.10 при восстановлении закрыты по
  STOP DRIFTUSDT, ALLOUSDT, ALGOUSDT (итог −22.33 USDT, комиссии 0.44);
  AXISUSDT закрыт по TAKE, Net +2.6699 USDT; BLUAIUSDT остаётся открытой под
  STOP/TAKE.
- Досрочное закрытие BLUAIUSDT (разрешено владельцем) трижды получило
  `service_unavailable`; вероятная причина — свежесть стакана больше 1000 мс
  (гипотеза, не доказана).

Пауза: Autopilot OFF, Robot RECONCILIATION_REQUIRED (последнее подтверждение),
Scanner STOPPED, самостоятельный MIRROR не активирован, ПК на `9f28ae09`.
Следующий этап: закрытие BLUAIUSDT → штатная остановка → fast-forward ПК →
включение MIRROR Standalone → наблюдаемая PAPER-приёмка.

---

## Предыдущий квест — 2026-10-18 — «Разорвать круг подготовительных задач»

Решение владельца: Result-First стал обязательным правилом (PR #535
объединён в `stable/adfb50b-forward`). Текущая задача —
устранить подтверждённые противоречия между старой процессной
документацией, GitHub-first и инструкциями агентов без ослабления
safety, без новых tooling-проектов и без запуска runtime.
Проверяемый результат: один узкий PR с согласованными контрактами,
отдельный owner-authorized merge после проверки; не объявлять
PAPER Robot принятым по результату документного PR.

После принятия процессного изменения вернуться к уже открытому
стеку PAPER_AUTO (#529, #530, MDC-DIAG-1, #534), повторно не
назначая аудит. Известное некритическое ограничение latency
FIX-1 принято владельцем; STOP/TAKE, continuity, fail-closed,
reconciliation и разрешения на merge/runtime остаются обязательными.
Фактическая готовность ноутбука/robot runtime этим не доказана.
XP/ачивки не начислять за PR или планирование.

---

## Предыдущий квест — 2026-10-15 — PROTECTION-2

База: stable `9ff0385`, включая merged #517/#518/#519. В существующем worktree
`.worktrees/auto-decisions-scan`, ветка `codex/protection-callback-timing`,
добавлена только коррелированная диагностика медленного protection callback.
Исходная причина задержек PROTECTION-1 пока не установлена.

Чтение будущей записи `Slow PAPER owner task`: прежнее `queue_latency_ms`
означает ожидание до callback; `processing_ms` — elapsed самого callback.
JSON `protection_timing` содержит тот же `event_id`, `callback_elapsed_ms`,
неперекрывающиеся этапы `state / limit / fill / protection / recovery`,
`stage_sum_ms`, `unmeasured_ms` и `accounting_valid`.
Проверка: сумма этапов + остаток = callback elapsed. Все времена монотонные,
не CPU time. `state` включает загрузку/декодирование кандидатов и проверку
ownership; другие чтения остаются внутри своего этапа. `limit` включает
сопоставление и применение fill; `fill` — последующую финализацию.
`sqlite_control_nested_ms` измеряет только BEGIN/COMMIT/ROLLBACK в общем
SQLiteStore._transaction: это вложенные интервалы, их нельзя прибавлять к
этапам. Это не весь SQL, не отдельный OS fsync и не все специализированные
ручные транзакции. Recovery измеряется одним отдельным этапом.
Для служебных callback без book event ID поле null; ID не выдумывается.
Новые подробности выводятся только выше существующего slow-warning порога.

Runtime/PAPER_AUTO не запускать. Рабочая PAPER DB, торговая логика и safety
не менялись. Нужна будущая запись реального медленного события; отсутствие
новой аварии не доказывает устранение задержки. XP/достижения не изменены.

---

## Предыдущий квест — 2026-10-15 — PAPER_AUTO PERFORMANCE RECOVERY

Текущая команда владельца приоритетнее прежних записей HORN/BACKLOG:
продолжить незавершённую работу Claude Code без запуска runtime и без изменений
рабочей PAPER DB. Основной checkout: stable/adfb50b-forward `79a9f62`.
Восстановлен существующий worktree `.worktrees/auto-decisions-scan`, ветка
`fix/auto-decisions-load-scan`; исходные benchmark и копии Claude сохранены.

Задача А: на одной копии БД Claude доказал полное равенство 5096 решений;
медианы старого метода 5334/4766 мс, SELECT с Python-фильтрацией и сортировкой
937/1023 мс. Минимальный патч `29f9f80` сохраняет account isolation,
порядок `(evaluated_at_ms, decision_id)` и opaque facts_json. Focused tests:
7 PASS; защищённая транзакция `20261014T221741Z-8e533509fd4e`: finish PASS.
Публикация в PR к stable; merge и runtime-приёмка ещё не выполнены.

Задача Б: узкий offline профиль на отдельной копии сохранённой Claude БД
`tmpjse7p7fd/c.sqlite3` (один AAVEUSDT LIMIT, открытых позиций нет).
Шесть синтетических non-crossing событий AAVEUSDT/AKEUSDT, 1000 уровней:
16.6–49.1 мс целиком, SQLite read 4.1–9.9 мс, LIMIT-этап вместе с его чтением
0.36–0.53 мс. Записей в этих событиях нет. Отдельный write probe только на
копии: BEGIN+UPDATE 0.88 мс, COMMIT включая sync 2.92 мс; WAL/FULL сохранены.
OS fsync отдельно не измерен. Задержка 0.5–1.4 с не воспроизведена;
причина аварии AKEUSDT не доказана, protection не исправлялся.
Следующее доказательство: сохранённое состояние перед аварией и соответствующий
market event либо отдельно разрешённое измерение реального медленного события.
Отсутствие воспроизведения не означает готовность PAPER_AUTO к возобновлению.

Backend/Scanner/Robot/Telegram не запускались; рабочая PAPER DB не открывалась
для записи. Тайм-ауты, ёмкость очереди, durability и LIVE не менялись.
XP и достижения не изменены. Квест в целом не завершён.

---

## Предыдущий квест — 2026-10-14 — HORN-1 «Рупор» / Broadening Formation

Команда владельца: новый активный квест — паттерн Broadening Formation
(Expanding Wedge). Этап HORN-1 — только дизайн:
`DOCUMENTS/SCANNER_BROADENING_FORMATION_HORN_1.md` (отдельный детектор
`geometry/broadening.py`, не внутри сходящегося `analyze_geometry`). Следующий
slice: HORN-2 — детектор + синтетика + негативные Gold, без Scanner/Telegram/
Robot. Реальный положительный Gold отсутствует: нужен один размеченный
владельцем график рупора.
Незавершённое, не потерять: Triangle Compression — PR #499 TRI-WAVE-1 открыт
(merge только владельцем), затем обязательный полный проход Scanner для
визуальной приёмки. Autopilot markPrice остаётся в отложенной очереди.
Runtime не запускать; PAPER DB/SHADOW/LIVE не трогать. XP не изменён.

---

## Квест (на паузе, приёмка не завершена) — 2026-10-14 — TRI-GEOMETRY-NEXT / Triangle Compression

Команда владельца: приоритет — завершить геометрию Triangle Compression.
Autopilot-задача «привязать runtime-источник Bybit markPrice для daily-loss
gate» (известный предел AUTOPILOT-DAILY-GATE-1) — в **отложенной очереди
Autopilot**, не отменена; PAPER_AUTO по-прежнему недоступен.
База: `stable/adfb50b-forward` / `df652788941050cc898b891e7ca525859eb17b91`.
Босс этапа: JASMY/KERNEL (владелец: reject, G-TRI-20261012). На HEAD JASMY уже
без геометрии; KERNEL — ложный треугольник `[164,194,108,186,108,194]`:
волна A=L108→B=H164 содержит подтверждённый L152, т.е. A→B не одна волна.
Следующий узкий slice: TRI-WAVE-1 (Triangle-only, без порогов): A и B должны
быть соседними в последовательности подтверждённых пивотов. Runtime не
запускать; PAPER DB/SHADOW/LIVE не трогать. XP и достижения не изменены.

---

## Активный квест — 2026-10-10 — AUTOPILOT A3 / SHADOW capital

Команда владельца и #446 заменяют прежний активный аудит. База:
`stable/adfb50b-forward` / `c0ceeb642809fb859cc419d84638fd73c156c09c`.
Квест: read-only PAPER portfolio collector, 1 РО = 250 USDT, общий лимит
19 РО, атомарный виртуальный SHADOW-резерв и facts_json audit.
Ручной рабочий LIMIT без общей identity = отдельный 1 РО.
Runtime не запускать; рабочую PAPER DB не менять; PAPER_AUTO недоступен.
Ворота: focused tests → CI → review PR в stable; merge только владельцем.
XP и достижения не изменены; #447/#448 остаются вне scope.

---

## 🏰 АКТИВНЫЙ КВЕСТ — 2026-10-09 — «Порядок в репозитории»

Владелец явно сменил приоритет: сначала доказательный аудит и минимальное исправление нестыковок GitHub/документации. Предыдущий квест «Первый PAPER-запуск на ноутбуке» **отложен, не завершён**. Проверенный пользователем старый ПК остаётся остановленным; фактический успешный ноутбучный старт ещё не предъявлен.

Основа: текущая команда владельца и верхний раздел `DOCUMENTS/BACKLOG.md` от 2026-10-09 (на документационной ветке до принятия). Рабочий stable `5435f29681052cc1f7a0e0b2d750d4dee08e100b` остаётся эксплуатационным checkpoint по handoff; без нового runtime evidence не утверждать больше.

Рейд: убрать подтверждённую путаницу источников текущего приоритета; сохранить исторические записи, защитные gates и selective backport. Исследование/документация — **без XP и ачивок**; результат рейда не объявлять до приёмки.

---

## ✅ RVL-G3 COMPLETE — 2026-09-30

PR #339 merged to `main` as
`a7bd7c3d9a16a07952709343d7678e354b857146`.

Validation:
- report unit tests: 3/3 PASS;
- Geometry Gold baseline: 5/5 PASS;
- changed vs baseline: none;
- false positives: none;
- false negatives: none;
- PONS anchor delta: upper/lower anchors, seconds, START and END all +0.

The report layer is test-only and does not change detector thresholds or
production Scanner/Robot behavior.

Next Geometry task: RVL-G4 — fix defect classes one at a time.

## ✅ RVL-G2 COMPLETE — 2026-09-29

PR #338 merged to `main` as
`6efeba677b30965a026b05f82284260280c60db3`.

Geometry Gold seed:
- PONS — positive anchor control;
- 1000BONKUSDT — forbidden wrong-anchor negative;
- 1000TOSHIUSDT — locality invariant;
- 1000XECUSDT — no-local-geometry negative;
- AEVO — formation-fit negative.

The seed references existing frozen OHLC; no candles were duplicated and no
production detector code or thresholds changed.

Focused owner-machine validation on PR head `ba4d6c9`:
`Ran 3 tests in 504.794s — OK`.

Next Geometry task is RVL-G3 baseline report. Do not start G3 automatically
without the next owner command.

## ✅ OFR-6 / OFR-7 CLOSED — 2026-09-29

PR #337 merged to `main` as
`8b3dc4ead6443ac39ddc8d737d115fac5be68319`.

Verified outcome:
- `Размер` -> `Объем: qty (notional USDT)` on position cards;
- compact chart labels `Entry / SL / TP` moved away from the latest candles;
- Robot and manual position cards expose read-only TradingView navigation;
- `⬅️ К позициям` remains available;
- invalid symbols fail closed to Back-only navigation;
- Robot PAPER acceptance run #316 completed SUCCESS on the final PR head.

The first CI attempt failed only because the manual-position test fixture passed
`SAGAUSDT` while asserting a `CELOUSDT` TradingView URL. The fixture was
corrected test-only before merge; production behavior was unchanged.

No Geometry implementation was started by this closure. According to the owner
queue, the next queued development area after the completed remediation chain is
Geometry at RVL-G2/G3/G4, subject to the owner's next command.

## 🔁 NEW BLOCKER — ROBOT DOES NOT SELF-RECOVER — 2026-09-29

After CASHCATUSDT was closed by `EMERGENCY_CLOSE`, the next owner interaction
showed:

`Робот: отклонено — Робот не готов к приёму новых сделок`

and Robot status:

`Запущен / Нужна сверка`.

No owner evidence showed an automatic return to READY. This is now `OFR-3A`
and is queued before Geometry. It is separate from the unknown trigger for the
emergency close itself.

Required outcome:
- identify the durable blocker;
- preserve fail-closed admission while state is genuinely uncertain;
- when authoritative state is flat/consistent and reconciliation succeeds,
  restore Robot READY automatically if that is the intended canonical flow;
- otherwise surface one explicit durable blocker instead of leaving an opaque
  permanent reconciliation state.

Canonical queue:
`DOCUMENTS/OWNER_FEEDBACK_REMEDIATION_QUEUE.md`.

## 🚑 PRIORITY INSERT — OWNER FEEDBACK REMEDIATION — 2026-09-29

The owner explicitly moved today's real feedback/blockers ahead of Geometry
implementation.

Current order:
`RVL-R6 evidence -> OFR-1..OFR-7 -> Geometry resumes at G2`.

Canonical queue:
`DOCUMENTS/OWNER_FEEDBACK_REMEDIATION_QUEUE.md`.

Key findings preserved:
- Box Robot candidate creation failures: B2/BANK/BNB/BNC;
- exact causes currently disappear with Scanner stdout;
- CASHCATUSDT closed via emergency protection path before ordinary STOP;
  top-level logs do not explain why, so network lag is unproven;
- 1INCHUSDT Box was already economically completed because frozen TAKE was
  reached before delivery; literal F(1.0) touch is not required;
- crossed Box grid needs per-slot MARKET catch-up + paired closing LIMITs;
- position-card chart is right-crowded and level labels are too bulky;
- card caption must show `Объем: qty (USDT notional)`;
- position card needs Open TradingView plus back-to-positions.

No Geometry production work should pre-empt these slices.

## ☀️ CHECKPOINT — OWNER FEEDBACK 2026-09-29

Preserve today's real owner findings:

- **TG-MON-1 closed by owner acceptance**: fresh `/monitoring` returned active
  candidates/buttons on the fixed code.
- **RVL-R6 same-process baseline**:
  backend `be72ef65-5167-44ef-a645-5c6ce447e49d`, Scanner RUNNING,
  protection healthy, ingress 0/64, high-watermark 0 at baseline. Final
  same-instance post-run metrics still required.
- **RVL-G1 complete**: Geometry Gold inventory/schema merged via PR #327.
- **Owner feedback register complete**: PR #328 created the canonical problem
  register.
- **New RH-FAIL-1/RH-DIAG-1**: B2/BANK/BNB/BNC Box cards lost Robot handoff
  while ordinary delivery succeeded; exact error cause was ephemeral console
  output. Persist sanitized failures before changing planner behavior.
- **New BOX-LATE-1 strategy requirement**: if current price has already crossed
  some frozen Box grid slots before submission, catch up each crossed slot with
  its own market part; leave untouched slots as original LIMITs; create a paired
  closing LIMIT for each caught part; keep the existing shared protection/STOP
  lifecycle. Exact paired closing-LIMIT price mapping remains to be decided
  before implementation.

No LIVE authorization. Current Scanner/RVL-R6 run must not be restarted merely
to investigate these queued findings.

## 🧾 OWNER FEEDBACK REGISTER — 2026-09-29

Owner feedback findings are consolidated in
`DOCUMENTS/OWNER_FEEDBACK_PROBLEM_REGISTER.md`.

New confirmed acceptance finding:
- B2USDT/BANKUSDT/BNBUSDT/BNCUSDT 5m Box cards were delivered without
  `🤖 Робот` and with the explicit candidate-creation failure warning;
- later BRETTUSDT showed a normal Robot button, so this is not a global Robot
  or Telegram outage;
- exact exception evidence was lost because the current implementation keeps
  the cause only in scrolling Scanner stdout;
- queue RH-FAIL-1 (candidate preparation failures) + RH-DIAG-1 (durable
  sanitized failure diagnostics) without interrupting the current same-process
  RVL-R6 run.

Already-known geometry, Telegram Menu, CELO manual PAPER, fixed TG-MON-1,
shutdown closure and correctly classified ARUSDT are included in the same
register to prevent duplicate rediscovery.

## 📐 GEOMETRY LAB — RVL-G1 COMPLETE — 2026-09-29

While RVL-R6 continued on the owner's live runtime, repository-only Geometry
inventory work completed without touching runtime state.

Completed:
- mapped exact frozen OHLC already present in repository;
- separated real archived evidence from synthetic detector controls;
- classified BSV/CORE and CARV/CPU/CROSS/CLO owner observations as RECOVERABLE;
- kept screenshot-only training references out of deterministic Gold;
- defined the compact case schema and first G2 seed.

Canonical document:
`DOCUMENTS/GEOMETRY_GOLD_INVENTORY.md`.

RVL-R6 remains the active Robot gate. Geometry next = RVL-G2 manifest/runner;
no geometry production fix has started.

## 🌙 NIGHT CHECKPOINT — 2026-09-29

Current owner acceptance evidence is preserved. Do not repeat completed checks.

### RVL-R6 evidence captured

Owner completed one full Scanner pass:
- scanned: **778/778** symbols;
- signals found: **186**;
- Telegram deliveries reported: **200**;
- Ikigai Box observations: **43**;
- elapsed: **104:55**.

After the pass, a fresh backend instance was observed with:
- `robot_admission_ready=true`;
- `paper_live_safe=true`;
- Robot protection `healthy=true`;
- no covered, armed, or unhealthy symbols;
- ingress `current_pending=0`, `high_watermark=0`;
- Scanner durable state `SCANNER_STOPPED`.

Important limitation: ingress metrics are process-local. Because this snapshot
came from a **new backend process instance**, zero high-watermark/overflow fields
prove the fresh runtime is clean, but do **not** retroactively prove that the
previous 104-minute process never overflowed.

Telegram `/robot` on the fresh runtime returned:
- Robot: **Запущен / Готов**;
- candidates under observation: **6**;
- Robot-owned open positions: **0**.

This is strong restart/recovery non-recurrence evidence. RVL-R6 is **not yet
declared PASS** until prior-run overflow evidence is resolved or a clean
sustained run captures the required same-process metrics.

### Telegram monitoring defect found and fixed

Owner reproduced:
- `/robot` saw 6 candidates;
- `/monitoring` update was consumed (offset advanced) but no reply appeared;
- Telegram Monitoring stayed `ready`;
- no loop exception was printed.

Root cause:
- Ikigai Box durable candidate IDs are long (`box-robot-<64hex>`);
- the old callback used the full ID in
  `monitor:candidate:<candidate_id>`, exceeding Telegram's 64-byte
  `callback_data` limit;
- Telegram returned an `ok:false` response that the monitoring list path did
  not validate, producing a silent failure.

PR #325 fixed this and merged to main as
`4ab838857519adbacfa8fb4d780b3461f2717851`:
- bounded deterministic callback token;
- token resolves only against current APPROVED candidates;
- collisions fail closed;
- legacy short callbacks remain compatible;
- Telegram delivery rejection is no longer silent;
- Robot PAPER acceptance GREEN.

Owner acceptance of the fixed `/monitoring` path is still pending after local
sync/restart on #325.

### Manual PAPER CELOUSDT

`/positions` shows `CELOUSDT Long 1.3`, average entry `0.075347`,
`sync_state=reconciliation_required`.

Its detailed card explicitly says:
**"Позиция не от робота — график недоступен"**.

Therefore:
- CELO is not Robot-owned;
- `/robot` correctly reports 0 Robot-owned open positions;
- CELO is separate manual/non-Robot PAPER reconciliation debt and must not be
  silently adopted or closed by Robot;
- future Manual Position Adoption design already covers this class.

### Owner feedback queued

Already documented and preserved:
- BSVUSDT 5m false-positive Box first impulse with internal corrective swing;
- CARV/CPU/CROSS/CLO 5m recurring post-breakdown secondary Box family;
- recurring Telegram Menu visibility symptom;
- Manual Chart → Autopilot handoff / explicit Position Adoption design.

Next session should begin from this checkpoint, not rediscover these items.

## ✅ SHUTDOWN INCIDENT CLOSED — 2026-09-28

Canonical owner stop is now proven on a clean cycle from main
`d3504c695c5793dde6c41cf952276535d56a324a` (#322):

- fresh desktop start reached Robot READY and Scanner RUNNING;
- one desktop `Остановить робота` action completed;
- backend/Telegram/stop windows closed without extra input;
- post-stop read-only proof: no listeners on 8765/8766, no PAPER backend,
  Telegram worker or new stop-shell process;
- five historical idle stop-shells from the old #316 `pause` behavior were
  separately removed after exact PID/command-line verification and did not
  recur on the clean #322 cycle.

The investigation path and recurrence fast path are recorded in
`DOCUMENTS/RUNTIME_KNOWN_FAILURE_FAST_PATH.md`. Do not repeat the #310-#322
shutdown investigation without contradictory new evidence.

This closes the shutdown sub-incident only. **RVL-R6 remains ACTIVE** until a
real sustained owner PAPER acceptance proves protection healthy, no
`ingress_overflow`, queue drain under multi-symbol traffic, and normal
reconcile/restart without recurrence.

## 📱 TELEGRAM MENU VISIBILITY — OWNER FEEDBACK 2026-09-28

During the current real run the desktop Telegram client again shows no visible
Menu button.

Prior server-side evidence already proved `menu_button.type=commands` and all
eight commands. Queue **TG-MENU-1** after RVL-R6: one bounded server-state
re-check, then, if still correct, investigate owner-visible client/UX access
rather than repeating already-proven Bot API wiring.

Do not restart/duplicate Telegram monitoring for this presentation symptom.
Current RVL-R6 continues unless command handling itself is proven broken.

## 🧭 OWNER SIGNAL FEEDBACK QUEUED — 2026-09-28

Two Geometry Quality tasks were captured from the current real Scanner run
without interrupting RVL-R6:

- **BSVUSDT 5m** — Ikigai Box false positive: first impulse contains a real
  internal corrective swing/zigzag, not just harmless opposite-colour pause
  candles. Queue as a negative Geometry Gold case and fix the general
  structural first-impulse rule.
- **CARVUSDT 5m** — possible missed Ikigai Box after an independently detected
  Compression Triangle. Queue as a source-time evidence recovery + positive
  missed-detection investigation; an earlier Triangle must not by itself
  suppress a later independent Box.

Detailed tasks and acceptance conditions are in `DOCUMENTS/BACKLOG.md`;
Geometry Gold inventory is updated in
`DOCUMENTS/DEVELOPMENT_VALIDATION_LOOP_PLAN.md`.

Additional owner feedback from the same run broadened CARV into a recurring
candidate family: `CARVUSDT / CPUSDT / CROSSUSDT / CLOUSDT 5m` show the
visual sequence `compression -> downside sloping-boundary break -> later compact
Box-like consolidation`. Queue this as one general Geometry Quality class, not
ticker-specific tuning.

Future terminal/Autopilot UX is also frozen as a queued design in
`DOCUMENTS/MANUAL_CHART_AUTOPILOT_HANDOFF_DECISION.md`: one context-aware
Autopilot action, explicit Да/Нет adoption prompt for an open manual position,
one shared Robot workspace, immediate Robot-owned-symbol awareness on every
terminal symbol transition, and machine-readable Manual Pattern Drafts for
manual chart/Fibonacci handoff. Manual positions remain manual unless explicit
fail-closed adoption succeeds.

Active gate remains **RVL-R6**. Do not interrupt the current owner PAPER
acceptance for these geometry findings unless the owner explicitly
reprioritizes.

## 🤖 ROBOT STABILITY CHECKPOINT — 2026-09-28

PR #305 merged as `76a89efa1d48f7821b16fb5fcddf8f6de6fda60b`.

Completed:
- RVL-R2 deterministic manager-path ENTRY_PENDING overload replay;
- RVL-R3 ingress and lifecycle coverage boundary;
- RVL-R4 production fix: pre-LIMIT high-rate coverage removed, temporary coverage arm established before resting LIMIT/grid creation, gap-free handoff to durable ENTRY_PENDING, Box covered too;
- RVL-R5 regression gate GREEN: Robot PAPER acceptance workflow run `36400222441` SUCCESS with 385 passed; focused local checks green apart from two verified pre-existing unrelated failures.

Active gate:
- RVL-R6 only — one canonical owner PAPER acceptance on merged main. Required evidence: Robot legal READY, protection healthy, no ingress_overflow, queue drains under real multi-symbol traffic, normal reconcile/restart does not recreate the incident.

Known non-blocking debt remains separate: W1 orphan LIMIT crash window, fence metric overwrite on empty-symbol fence overflow, and exact source of the post-#293 64/64 incident not proven to reconcile alone.

## 🌙 CHECKPOINT НА НОЧЬ — 2026-09-28

Сегодняшний Box/Runtime acceptance сохранён, повторять пройденное не нужно.

Закрыто:
- no-WATCH owner contract;
- PR #300 tick-normalized Box grid/TAKE;
- frozen `2ZUSDT 1m` regression PASS;
- focused Box planner 11/11 PASS;
- one-action desktop start proof;
- реальный `AKEUSDT 5m -> 🤖 Робот -> Сигнал принят`;
- server-side Telegram Menu/8 commands подтверждены Bot API.

ARUSDT 1m классифицирован: это не Box-баг. Frozen stop-math дал
`NO_VALID_STOP_EXISTS`: RR>=2 требует STOP >= 4.780, а STOP строго за P4
требует <= 4.777. Пересечения нет, поэтому отсутствие `🤖 Робот` корректно.

Следующее действие разработки — основной P0 gate RVL-R6:
одна полная owner PAPER acceptance на текущем merged main. RVL-R2..R5 уже
закрыты и не повторяются.

## 🎯 АКТИВНЫЙ РЕЙД — «Две лаборатории»

**Приоритет:** P0  
**Канон:** `DOCUMENTS/DEVELOPMENT_VALIDATION_LOOP_PLAN.md` §§10–13  
**Активный квест:** **RVL-R6 — canonical owner PAPER acceptance**

Цель рейда: закрыть два главных блокирующих босса v0.1 без повторных длинных
циклов ручной проверки.

### 👹 Босс 1 — «Переполненный шлюз» / Robot Stability

Очередь:
1. ✅ RVL-R1 — replay contract/runner: PR #296, Robot PAPER acceptance #226 PASS;
2. ✅ RVL-R2 — реальный класс continuous `ENTRY_PENDING` overflow воспроизведён;
3. ✅ RVL-R3 — точная граница ENTRY_PENDING coverage;
4. ✅ RVL-R4 — минимальный production fix;
5. ✅ RVL-R5 — replay pack + focused PAPER CI;
6. ▶ RVL-R6 — один реальный owner PAPER acceptance.

Босс не считается поверженным до RVL-R6 PASS.

### 📐 Босс 2 — Geometry Quality

После Robot Stability:
RVL-G1 inventory/schema → G2 first gold set → G3 baseline report → G4
defect-class fixes → G5 invariants → G6 один полный owner Scanner acceptance.

### 🧰 После боссов

RVL-V1 compact validation report; RVL-V2 bounded capture только при доказанной
необходимости; RVL-V3 tier-aware CI.

Autopilot и остальной feature expansion сохранены в документации, но находятся
в Таверне ожидания до прохождения двух quality gates либо явного нового решения
владельца.

**Следующий технический outcome:** завершить RVL-R6: sustained real
multi-symbol PAPER traffic, protection healthy без `ingress_overflow`, queue
drain и normal reconcile/restart без повторения инцидента. Shutdown-path уже
отдельно доказан и не требует повторного расследования.

XP за сам план/очередь не начисляется.

## 🎯 Активный процессный квест — «Каждый баг оставляет карту»

**Статус:** OWNER-APPROVED / DOCUMENTED 2026-09-27  
**Канон:** `DOCUMENTS/DEVELOPMENT_VALIDATION_LOOP_PLAN.md`

После повторного реального `ingress_overflow` меняется не safety, а путь разработки:
каждый воспроизводимый реальный дефект сначала превращается в детерминированный fixture/replay, затем исправляется локально и только после GREEN нижних ворот снова тратит время владельца на реальную acceptance.

Два главных босса проекта до отдельного owner reprioritization:
- 🛡️ **Robot Stability** — «Переполненный шлюз» остаётся RED: #293 сократил reconcile примерно с 9.1 с до 1.4 с, но очередь снова достигла 64/64 и 2ZUSDT получил `ingress_overflow` при `ENTRY_PENDING` coverage;
- 📐 **Geometry Quality** — клинья/треугольники/анкеры переводятся на compact geometry golden set из реальных candles + expected anchors/negative cases.

Новые ворота разработки: **FAST → REPLAY → PAPER CI → OWNER ACCEPTANCE**.
Replay — developer regression, а не замена полного owner Scanner pass. Полный Scanner acceptance по-прежнему только один complete eligible-universe run с обычным Telegram и всеми integrated patterns.

Следующий технический slice для текущего P0: создать первый continuous multi-symbol `ENTRY_PENDING` runtime replay без искусственных drain barriers и доказать текущий overflow как RED до следующего production fix.

# BybitScanner — состояние кампании

Статус: ACTIVE  
GAME_MODE: ACTIVE  
Обновлено: 2026-09-27  
Назначение: компактная игровая проекция текущего GTD/backlog состояния для автоматического восстановления в новом чате.

> Этот файл не задаёт технический приоритет сам по себе. При конфликте текущая
> команда владельца и `DOCUMENTS/BACKLOG.md` имеют более высокий приоритет.

## 🖥️ Канонический ручной запуск владельца

Постоянная пользовательская точка входа: ярлыки на рабочем столе
`start_scanner`, `Запуск робота` и связанный ярлык остановки.

Новые результаты разработки Scanner/Robot/runtime должны автоматически
подключаться под этот существующий desktop-путь. Владелец не должен каждый
раз объяснять, чем он запускает систему, или переходить на новый терминальный
workflow. Ассистент обязан апгрейдить target/scripts за ярлыками и проверять
их соответствие текущему canonical runtime перед acceptance. Сам запуск
остаётся ручным действием владельца.

Runtime checkpoint 2026-09-27: desktop Robot start/stop path migrated and
owner-verified end-to-end. PR #280 fixed canonical safe-stop module invocation;
final stop persisted `ROBOT_STOPPED / ROBOT_STOPPED` with backend/Telegram
left alive by design. Future recurring runtime incidents must use
`DOCUMENTS/RUNTIME_KNOWN_FAILURE_FAST_PATH.md` before exploratory diagnosis.

## P0 interruption — Robot protection ingress, 2026-09-27

Активный квест: устранить повторный `ingress_overflow` без ослабления защиты.
Autopilot и PR #291 заморожены по текущей команде владельца.
Один bounded snapshot: 2ZUSDT/ARBUSDT/ARKUSDT = ENTRY_PENDING,
APPROVED/RETEST_DETECTED без ордеров/позиций/обязательств; durable version 91,
RECONCILIATION_REQUIRED. Slowest owner: canonical reconcile, 9065.29 ms.
Подтверждён обход candle cache в default recovery geometry provider.
Минимальный fix реализован в `codex/robot-recovery-ingress` от dedf1fd:
recovery geometry читает прогретый cache, missing/stale evidence fail-closed.
Focused evidence: 36 existing unittest checks PASS; после исправления test fixture
11 pytest checks + 2 subtests PASS (production provider, burst, FIFO, crossing,
duplicate fill, real overflow). Runtime не обновлялся; PR/merge не создавались.
Приём кандидатов и live acceptance пока не восстановлены; XP без изменений.

## Кампания

**«PAPER Robot: Гильдия паттернов»**

## Текущий уровень

- XP: **310**
- Уровень: **3 — Следопыт клиньев**
- Серия: **Комбо переиспользования ×1**

Канонический XP/ачивки/loot теперь восстанавливаются из
`DOCUMENTS/QUEST_REWARD_LEDGER.md`; этот файл — только текущая проекция.
Baseline ledger был зафиксирован на **140 XP**; затем reward reconciliation
2026-09-27 добавил только доказанные post-baseline outcomes. Текущий
канонический итог: **310 XP** (включая +25 за «Быстрая статистика», 26.11.2026). Планирование, документация, количество коммитов
и тестов сами по себе XP не добавляют.

## 🏆 Reward reconciliation — 2026-09-27

После baseline 140 XP были пропущены шесть доказанных post-baseline outcomes:
Telegram Menu (+25), shared Pattern → Robot handoff (+25), truthful Box Robot
affordance (+25), ingress-overflow evidence (+10), dual-timeframe contract
proof (+10) и завершённый owner-verified desktop runtime composition (+50).

Итого: **285 XP, уровень 3 — «Следопыт клиньев»**.

AIGENSYN не начислен повторно, потому что его production fix/merge предшествует
migration baseline. Draft PR #267 по карточке позиции также не начислен:
реальная Telegram acceptance/merge boundary ещё не закрыта.

## ✅ Побеждённый босс — Ikigai Box «Кривой первый импульс»

AIGENSYNUSDT 5m geometry defect закрыт.

- required first production slice выполнен на **Opus 5.5**;
- implementation commit:
  `1ce2aaa12920d1e6a407fe2268173299ce69fdb6`;
- first impulse теперь заканчивается на первом подтверждённом terminal structural
  pivot по существующей mirrored 3/3 pivot semantics;
- later second-leg progress больше не переносит исторический B с 19:05 на 20:00;
- harmless 1–2 opposite-colour pause candles не обрывают импульс без confirmed
  counter-swing;
- AIGENSYN regression находится в current `main`;
- `Ikigai Box detector` workflow #82: **SUCCESS**.

RED/diagnosis/Opus implementation этого дефекта повторять нельзя без нового
противоречащего evidence.

## Последний reconciliation checkpoint — 2026-09-26

Обязательный долг синхронизации/reconciliation закрыт.

- `C:\BybitScanner-sync-20260926` fast-forward синхронизирован с текущим `main`;
- `C:\BybitScanner-box-robot-run` синхронизирован с текущим `main` и сохраняет
  локальные launcher-файлы;
- уникальные локальные дельты `C:\BybitScanner` для
  `geometry/ikigai_box_chart.py` и `start_scanner.bat` сохранены побайтово
  в `C:\BybitScanner-reconciliation-backup-20260926\main-local`; сам dirty
  checkout не очищался и не перезаписывался;
- PAPER backend поднят на актуальном коде без Scanner и без LIVE;
- protection coverage восстановлено в healthy state;
- explicit operator reconciliation успешно перевёл Robot из
  `ROBOT_RUNNING / RECONCILIATION_REQUIRED` в
  `ROBOT_RUNNING / PAUSED`;
- открытая RDWUSDT PAPER-позиция не закрывалась; вход, durable trade,
  protection и ownership были согласованы; unresolved protection obligations = 0;
- admission остаётся закрытым, Scanner не запускался.

Backup и dirty локальный checkout пока сохраняются; не удалять их только ради
cleanup. Следующий активный этап — один полный owner-run PAPER acceptance.

## 🎯 Активный квест

### Рейд «Автопилот — охотник без рук»

**Приоритет:** P0  
**Статус:** IMPLEMENTATION PLAN FROZEN; NEXT = STAGE A SHADOW FOUNDATION  
**Канонический план:** `DOCUMENTS/ROBOT_AUTOPILOT_IMPLEMENTATION_PLAN.md`

**Цель:** Robot сам находит поддерживаемые кандидаты, проверяет их через
единые admission/risk gates и в PAPER_AUTO передаёт разрешённые сделки в уже
существующий Robot execution/protection/recovery lifecycle без нажатия
владельцем `🤖 Робот`.

Архитектурный контракт:
- discovery/selection — новый слой;
- immutable candidate/plan — существующие pattern adapters;
- admission — только существующий canonical boundary;
- execution/protection/reconcile — только существующий Robot;
- сначала `OFF → SHADOW`, затем `PAPER_AUTO`;
- SHADOW ничего не торгует и должен объяснять WOULD_ADMIT / WAIT / REJECT;
- WATCH не торгуется;
- LIVE запрещён;
- portfolio/risk значения для unattended PAPER не изобретаются кодом и должны
  быть явно заморожены до Stage D.

Последняя подготовленная добыча: PR #288 merged as
`6e865536cd1cd1a5cf7a7211576e1fe5d8b57be8`; Box manual admission boundary
теперь отделён от Scanner, поэтому поверх него можно строить Autopilot без
скрытого auto-admission.

**Следующий кодовый slice:** Stage A — durable Autopilot
`OFF/SHADOW/PAPER_AUTO` state + pure read-only SHADOW policy + минимальный
audit решений. Никаких order/admission mutations в этом slice.

## 🕓 Предыдущий активный квест — acceptance остаётся в очереди

### Рейд «Один запуск — весь прототип»

**Приоритет:** P0  
**Статус:** ONE-ACTION INTENT COMPLETE; FINAL FULL OWNER ACCEPTANCE RUNNING / NOT YET COMPLETE  
**Цель:** сделать один канонический owner-start путь, после которого PAPER
backend, Robot protection/admission, Telegram callbacks/menu и Scanner имеют
по одному владельцу, одну runtime authority и проверенную readiness-цепочку.

Причина переключения: 2026-09-26 длинный acceptance-run был начат после
неполного preflight. Backend и Robot были READY, но Telegram callback worker
не работал; дополнительно обнаружен split-brain Scanner ownership:
standalone `main.py` и backend `ScannerControlRuntime` являются разными
владельцами и могут породить дубли.

**Этапы рейда:**

- [x] PR #249 merged (`2032188`): one-pass authoritative Scanner runtime с pause/resume/stop;
- [x] PR #251 merged (`b02e330`): canonical launcher больше не запускает standalone `main.py`; Scanner стартует через backend `/api/scanner/start`;
- [x] PR #252 merged (`1e07dec`): Telegram getUpdates worker теперь singleton + observable readiness;
- [x] PR #254 merged (`fe56450`): backend bind/reserve 127.0.0.1 listener происходит ДО REST/WebSocket/SQLite/runtime/recovery side effects;
- [x] PR #253 merged (`18fc8c2`): Scanner restart-safe + launcher lifecycle-aware;
- [x] PR #255 merged (`0f209e7`): backend `/api/health` теперь подтверждает canonical PAPER backend, live owner и database identity;
- [x] PR #256 merged (`f7815fe`): canonical launcher переиспользует уже живой canonical PAPER backend с совпадающей database identity;
- [x] startup-path закрыт fail-closed: backend PR #257, Robot admission PR #258, Robot/protection barrier PR #259, Telegram DB identity health PR #260, launcher Telegram/backend identity match PR #261, backend PAPER/config safety health PR #262, launcher safety enforcement PR #263;
- [x] PR #265 merged (`15ad7aa`): failure Robot candidate persistence теперь даёт одно owner-only Telegram warning после обычной доставки сигнала, без декоративной Robot-кнопки и без утечки exception/DB/path деталей;
- [x] PR #264 merged (`5852a09`): explicit 1m Wedge больше не observational-only; Robot handoff строится только после успешного evidence projection/cursor и остаётся fail-closed при ошибке;
- [x] PR #266 merged (`90b8559`): stale FLOCK synthetic fixture приведён к owner rule 2026-09-23 — A теперь actual local reversal origin; detector не менялся, red-core и 55%/12% box-boundary coverage сохранены; Ikigai Box detector CI SUCCESS;
- [x] 2026-09-27 owner desktop launch доказал backend READY, PAPER/LIVE safety, Robot RUNNING/READY, admission/protection READY, Telegram Monitoring на той же DB и реальный Scanner traversal;
- [x] Scanner Pause/Continue state semantics подтверждены owner-run: пауза реально остановила новые сигналы, повторный вход показал ту же `/scanner` как `▶ Продолжить сканер`;
- [x] PR #271 merged (`e0afeee`): общий Telegram Menu reassert после owner messages/callbacks;
- [x] PR #274 merged (`878d18d`): общий Pattern → Robot pre-admission handoff для Wedge/L-shape;
- [x] PR #275 merged (`03d19cb`): у non-executable Ikigai Box убран ложный `🤖 Робот` status-affordance; Box execution остаётся fail-closed до authoritative executable contract;
- [x] PR #276 merged (`0f72355`): canonical tracked safe-stop path без process-title kills/forced close;
- [x] owner-PC: current `main` загружен, desktop Robot start/stop path перенаправлен на canonical tracked launchers и safe-stop owner-run подтверждён;
- [x] P0.5: PR #285 (`543168420afaab3b0dde9be083969ff867b69263`) реализовал общий Runtime Intent Reconciler; owner-run desktop `Запуск робота` доказал one-action ALL до Robot READY + Scanner RUNNING;
- [ ] завершить чистый полный owner-run PAPER acceptance после текущих P0 stability gates. Частичный checkpoint уже доказал реальный CONFIRMED AKEUSDT 5m -> `🤖 Робот` -> `Сигнал принят`; server-side Telegram Menu подтверждён Bot API. ARUSDT 1m больше не считается blocker: frozen stop-math доказал корректный fail-closed non-executable setup under P4 + net RR >= 2.

**Награда:** без XP за документацию/рефакторинг; награда только за доказанный
полный запуск без ручного кризисного восстановления.

Предыдущий рейд «Г-образные врата» не отменён: PR #248 merged, но его
реальная PAPER acceptance временно ждёт завершения этого P0 operational gate.

## 🧭 Новый P0-квест — «Одно намерение — один запуск»

Owner evidence 2026-09-27 показал новый orchestration gap: после штатного
safe-stop нормальный desktop `Запуск робота` остановился на
`robot_admission_ready=false`, потому что Robot был корректно
`ROBOT_STOPPED / ROBOT_STOPPED`. Для продолжения требовался отдельный
Telegram START и повторный запуск ярлыка.

Это больше не считается допустимым normal UX.

Канонический план:
`DOCUMENTS/RUNTIME_INTENT_RECONCILER_PLAN.md`.

Цель квеста: владелец одним действием задаёт `SCANNER`, `ROBOT` или `ALL`;
система сама проверяет authoritative state, запускает/reuse'ит зависимости,
делает допустимые START/RESUME/reconcile переходы, перепроверяет postconditions
и либо достигает desired state, либо один раз возвращает точный
неисправимый blocker. Ручные промежуточные проверки/переключения в normal
flow запрещены.

Full owner acceptance остаётся обязательным, но теперь идёт **после** этого
P0 gate и должен доказать именно one-action запуск из безопасного
неподготовленного состояния.

## 🚧 Временные ворота активного рейда

### «Портал не должен исчезать»

Owner-run 2026-09-27 подтвердил Scanner Pause/Continue semantics, но выявил
общий UI-дефект: после управляющего действия Telegram Menu button может исчезнуть
из уже открытого чата и появиться только после повторного входа. Dynamic
`/scanner` label при этом корректно меняется на `▶ Продолжить сканер`.

PR #271 merged as `e0afeee`; common menu-button lifecycle исправлен в
repository state. До загрузки current `main` на owner PC прежний runtime всё
ещё остаётся pre-fix evidence, а не acceptance исправления.

### «Один портал для всех зверей»

Ikigai Box сигнал показал `🤖 Робот`, но callback открыл только Robot status,
поскольку текущий Robot state-machine поддерживает Wedge, а не Box candidate
admission. Это признано архитектурным boundary defect: общий Telegram/Robot
lifecycle не должен заново проектироваться для каждого паттерна.

Канонический стандарт:
`DOCUMENTS/PATTERN_ROBOT_INTEGRATION_STANDARD.md`.

PR #274 merged as `878d18d`: общий pre-admission handoff вынесен в
`pattern_robot_integration.py`; Wedge и L-shape используют один boundary.
L-shape дальше уже идёт через общий admission/monitor/execution/protection/
reconcile lifecycle. PR #275 merged as `03d19cb`: Box больше не показывает
ложный Robot status-action. Box execution остаётся намеренно закрытым до
authoritative executable contract.

### «Переполненный шлюз»

Robot protection ingress ранее дал `ingress_overflow`, после чего штатный
fail-closed recovery аварийно закрыл owned позиции и оставил Robot в
`ROBOT_RUNNING / RECONCILIATION_REQUIRED`. Аварийное закрытие не считать
дефектом защиты; отдельный незакрытый босс — причина переполнения ingress.
Перед новыми PAPER admission требуется штатная evidence-based сверка.


### «Сломанный телепорт Codex»

Read-only разбор торговли Robot за 25.09.2026 ещё не выполнен. Codex Desktop
повторно отвечает `401 Incorrect API key`, хотя локальная диагностика
подтверждает ChatGPT auth, отсутствие сохранённого API key и доступность
ChatGPT endpoint. Desktop остаётся на 26.917.9434.0 при доступной
26.924.1866.0; встроенное обновление пока не меняет установленную версию.
Сначала восстановить рабочий Codex Desktop, затем сделать только read-only
аудит сделок/PnL. Отдельный `helper_sandbox_lock_failed` не считать дефектом
BybitScanner без доказанной связи.

## 🗓️ План на сегодня — 2026-09-27

Binding owner order:

1. 🧭 **P0 — Постоянный Telegram Menu**
   - довести PR #271;
   - Menu не исчезает после Scanner/Robot owner actions;
   - та же `/scanner` мгновенно отражает Pause/Continue/Start state.

2. 🧩 **P0 — «Один портал для всех зверей»**
   - реализовать общий Pattern → Robot integration contract;
   - общий candidate/admission, execution ownership, protection, position cards,
     lifecycle notifications, monitoring/reconcile;
   - pattern-specific оставить только evidence + trading strategy adapter.

3. 🐉 **P0 — Миграция паттернов на общий lifecycle**
   - Wedge сохранить как reference adapter;
   - Box: убрать misleading status action и подключать реальный candidate только
     через общий admission;
   - L-shape: тот же shared lifecycle со своими trading rules;
   - не изобретать недостающие strategy parameters.

4. 🖥️ **P0 — Закрыть desktop runtime debt**
   - GitHub-side safe stop закрыт PR #276 (`0f72355`);
   - remaining owner-PC step: загрузить current `main`, перенаправить постоянные Robot start/stop shortcuts на canonical tracked launchers;
   - затем runtime-check safe stop; GitHub-side safe-stop work не повторять.

5. 👹 **P1 — Ikigai Box «Кривой первый импульс»**
   - продолжить уже доказанный AIGENSYN RED на Opus 5.5;
   - diagnosis не повторять.

6. 🏁 **P1 — Один чистый полный owner-run acceptance**
   - только после загрузки P0 fixes;
   - полный universe, обычный Telegram, все integrated patterns;
   - Menu persistence + Pause/Continue + real Robot candidate admission where supported.

7. 🏢 **P2 — Full dual-timeframe 5m→1m**
   - per-symbol 5m then 1m;
   - independent symbol × timeframe × pattern × formation state.

Текущий pre-fix Scanner run полезен как exploratory evidence, но не может
принять исправления, которых в его runtime ещё нет.

## 📜 Исторический план — 2026-09-26

Работаем строго в таком порядке:

1. 🧹 **Разобрать старые открытые PR недели**
   - закрыть superseded/obsolete;
   - оставить только реально нужные;
   - ничего не merge'ить механически.

2. 🎨 **Карточка открытой позиции Robot**
   - увеличить пространство справа от последних свечей;
   - убрать слово «Вход», оставить уровень/цену;
   - «Стоп» / «Тейк» заменить на `SL` / `TP`;
   - уменьшить execution triangles;
   - цвет контура по направлению позиции;
   - `Размер` = quantity + USDT notional;
   - добавить под карточкой кнопку **«Открыть в Trading View»** для текущего symbol;
   - под всеми Scanner-сигналами переименовать существующую TradingView-кнопку в **«Открыть в Trading View»**.

3. 👹 **Ikigai Box — «Кривой первый импульс»**
   - AIGENSYNUSDT 5m;
   - исправлять общий first-impulse construction rule;
   - FLOCK regression не переоткрывать без нового доказательства.

4. 🏢 **Полный dual-timeframe Scanner 5m→1m**
   - для каждого symbol сначала 5m, затем сразу 1m;
   - независимые symbol × timeframe × pattern × formation identity/dedup/evidence.

Этот порядок действовал 2026-09-26 и теперь сохранён только как исторический checkpoint.

## 📜 Historical owner order — 2026-09-26 (superseded 2026-09-27)

Исторический порядок работ владельца:

1. 🧹 **Разобрать старые открытые PR недели** — triage открытых PR: закрыть superseded/obsolete, оставить только реально нужные; ничего не merge'ить механически.
2. 🎨 **Карточка открытой позиции Robot** — Telegram position card refinement без изменения торговой логики; добавить под карточкой кнопку **«Открыть в Trading View»** для её symbol и унифицировать подпись соответствующей TradingView-кнопки под **всеми Scanner-сигналами** на **«Открыть в Trading View»** (сейчас signal-кнопка подписана `📈 Open TradingView`).
3. 👹 **Ikigai Box — «Кривой первый импульс»** — AIGENSYNUSDT 5m и общий first-impulse construction rule; FLOCK regression уже закрыт и не должен переоткрываться без нового доказательства.
4. 🏢 **Полный dual-timeframe Scanner 5m→1m** — per-symbol 5m then 1m, независимые symbol × timeframe × pattern identities/dedup/evidence.

Этот owner order **временно supersede'ит** прежнее утверждение, что следующий шаг — немедленный полный PAPER acceptance. Acceptance остаётся обязательным финальным gate для соответствующих Scanner/runtime изменений, но не должен вытеснять перечисленные четыре задачи раньше времени.

## Очередь после активного квеста

### 2. 👹 Босс «Кривой первый импульс»

Ikigai Box first-impulse geometry. Конкретный дефект: AIGENSYNUSDT 5m.

Правило владельца:

- отчётливая встречная коррекционная волна завершает первый импульс;
- допускаются только 1–2 небольшие встречные свечи как пауза;
- если они формируют отдельный локальный counter-swing, это уже конец импульса.

Связанный FLOCK baseline рассматривается в том же geometry-slice только если
причина действительно общая.

### 3. 🧰 Побочный квест «Приодеть карточку позиции»

Telegram open-position card:

- больше места справа от последних свечей;
- убрать слово «Вход», оставить уровень/цену;
- «Стоп» / «Тейк» -> `SL` / `TP`;
- уменьшить execution triangles;
- цвет контура по направлению;
- `Размер` = quantity + USDT notional;
- добавить под карточкой позиции кнопку **«Открыть в Trading View»** для текущего symbol;
- под всеми Scanner-сигналами переименовать существующую TradingView-кнопку в **«Открыть в Trading View»**; сейчас общий signal keyboard использует `📈 Open TradingView`.

Торговую логику не менять.

## Таверна ожидания / отложено

- **Рейд «Много зверей — один тикер»** — multi-pattern Scanner:
  все паттерны 5m -> все паттерны 1m -> следующий тикер.
- **Квест «Ночной дозор»** — FocusedPatternMonitor для новых структур после
  ухода Full Scanner.
- синхронизация/ручной restart PC runtime с сегодняшним новым main — только
  когда владелец решит перезапускать runtime; не прерывать текущую сессию
  автоматически.
- полный real Scanner acceptance — только по существующему owner-run правилу.

## Открытые ачивки

- ✅ **«Повелитель барьера»** — #237: reconnect barrier больше не уничтожает
  валидные pre-disconnect события из-за задержки owner FIFO.
- ✅ **«Феникс»** — reconcile восстановил корректный Robot lifecycle без ручных
  правок БД; затем владелец штатно вернул Robot в READY через Telegram.
- ✅ **«Новый монстр, старый движок»** — #274: L-shape/Wedge идут через общий Pattern → Robot handoff без второго execution engine.
- ⬜ **«Один тикер — много зверей»** — будущий multi-pattern Scanner.
- ⬜ **«Оба этажа зачищены»** — будущий полный 5m+1m per-symbol traversal.
- ⬜ **«Ночной дозор»** — будущий FocusedPatternMonitor.
- ✅ **«Контекст не потерян»** — 2026-09-27 новый чат без ручного handoff
  восстановил из репозитория актуальный проектный state и видимый игровой
  режим; зафиксировано в `QUEST_REWARD_LEDGER.md` без дополнительного XP.


## Последняя доказанная добыча

- ordered disconnect/reconnect continuity barrier;
- regression/acceptance proof для protection continuity;
- единый owner desktop runtime start/stop path с доказанными PAPER/LIVE safety,
  Robot admission/protection, Telegram same-DB readiness и canonical safe-stop;
- `DOCUMENTS/RUNTIME_KNOWN_FAILURE_FAST_PATH.md` — короткие повторно используемые
  пути диагностики/recovery, чтобы не расследовать известные runtime-сбои с нуля;
- Opus 5.5 structural terminal-pivot fix для AIGENSYN first impulse, подтверждённый Ikigai Box detector CI #82;
- `DOCUMENTS/PATTERN_ROBOT_INTEGRATION_STANDARD.md` — общий Signal → Robot
  integration/UX контракт для всех паттернов;
- `DOCUMENTS/QUEST_REWARD_LEDGER.md` — append-only authority для XP,
  ачивок и reusable loot;
- два утверждённых архитектурных плана:
  multi-pattern Scanner и FocusedPatternMonitor;
- русская GTD Quest System;
- стабильный Custom Instructions bootstrap для автоматического нового-чата и
  быстрого освежения контекста;
- 2026-09-27 новый чат подтвердил полный repository-driven bootstrap вместе с
  видимым игровым response-mode; ачивка «Контекст не потерян» открыта.

## Response-mode contract

Пока `GAME_MODE: ACTIVE`, новый или продолжающийся BybitScanner-чат должен не
только загрузить этот save-game, но и **видимо продолжать работу в русском
игровом/GTD режиме**. На рабочих переходах кратко использовать актуальную
игровую сущность (рейд, квест, босс, ворота, добыча, достижение), не раздувая
технические ответы. Если после bootstrap ответ стал обычным техническим и
игровой слой пропал, это считается потерей режима и должно быть исправлено
автоматически до отправки следующего ответа.

`GAME_MODE: ACTIVE` не меняет техническую authority, scope, safety,
acceptance, runtime ownership или PAPER/LIVE permissions.

## Правило автоматического восстановления

При первом BybitScanner-сообщении нового ChatGPT-чата:

1. загрузить `AGENTS.md`;
2. восстановить минимальный task-scoped контекст;
3. прочитать этот файл;
4. сверить его с верхним текущим priority index в `DOCUMENTS/BACKLOG.md`;
5. если пользователь в новом чате сразу даёт новый приоритет — он побеждает;
6. продолжить уже в русском игровом режиме;
7. не просить пользователя вручную переносить этот контекст.

Если этот файл устарел относительно BACKLOG, исправить его при ближайшем
документационном checkpoint, а не следовать устаревшему квесту.

В существующем чате короткая команда владельца «освежи контекст» означает
быстро сверить этот save-game с актуальными BACKLOG/owning spec и сообщить
только важное изменение. Команда `э` продолжает активный квест; если state
сомнительно свежий, перед продолжением выполняется такое быстрое освежение.
