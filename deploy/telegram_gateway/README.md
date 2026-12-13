# Cloudflare direct Gateway — canonical operating route

**Current architecture:** VPS → existing Cloudflare Worker `bybitscanner-gateway` → Telegram Bot API directly. The old Vercel proxy was retired by [PR #964](https://github.com/svobodaXXI/BybitScanner/pull/964) on 09.11.2026; the owner reaffirmed NO VERCEL on [19.11.2026](https://github.com/svobodaXXI/BybitScanner/issues/684#issuecomment-6998160892). [Production evidence on 19.11](https://github.com/svobodaXXI/BybitScanner/issues/684#issuecomment-6998764374) confirmed direct Worker subrequests to Telegram. This is historical deployment evidence, not proof of today's availability or delivery.

Do not propose Vercel checks, deployments, quota changes, or restoration of the retired route for current Gateway incidents. The old HTTP 402 is historical, not a current diagnosis. Keep the existing VPS URL and single Telegram consumer.

VPS endpoint: `https://bybitscanner-gateway.svoboda21vekaru.workers.dev`. A timeout on `/health` must be diagnosed against current VPS → Cloudflare reachability and existing Worker production state; verify Telegram delivery separately. No domain purchase or provider switch is implied.

- Source: `cloudflare_proxy_worker.mjs` re-exports the existing tested
  `worker.mjs` API handler; Wrangler bundles the local module. The deployed
  Cloudflare version must be attested separately. No Vercel fetch or env is
  required.
- Existing Worker name: `bybitscanner-gateway`. Existing VPS URL is unchanged.
  Do **not** create a second bot/Worker/getUpdates consumer.
- **Source and host are separate authorities.** Upload a staged Cloudflare version
  from an exact reviewed GitHub checkout of `stable/adfb50b-forward` on the
  authorized workstation/CI, not the VPS installation. The installed VPS
  Backend SHA can legitimately lag GitHub stable and is not a condition for
  `wrangler versions upload`. In particular, `STABLE_SHA_UNAVAILABLE_ON_VPS`
  must not block **Cloudflare staging**; diagnose a real SSH/host routing issue
  only when a VPS-dependent action is explicitly authorized. Do not transfer
  or install GitHub source onto VPS just to stage the Worker.
  Cloudflare version ID and **active deployment** are separate facts:
  uploaded != production; verify both independently and never infer cutover
  from `/health=200`.
- **Before any deploy**, verify the three required Cloudflare Worker **Secrets** (not plain
  variables) under the existing Worker; provision only missing bindings under separate owner authorization: `GATEWAY_SHARED_SECRET` (exactly the
  current VPS gateway secret), `TELEGRAM_BOT_TOKEN` (existing bot token),
  `TELEGRAM_CHAT_ID` (fixed existing owner destination). Use owner-controlled
  secret storage; never paste values into PRs, chats, CI logs, or repo files.
  `wrangler.toml` declares these bindings required: absent secrets block the
  deployment. Setting secrets may create a new Worker version; coordinate
  any such rollout with separate owner authorization.
- CI always runs the focused direct-routing/auth/single-consumer-safe tests.
  **Merging a PR does not deploy.** After a separate owner deploy authorization,
  dispatch the existing `Cloudflare Telegram Gateway deploy` workflow on
  `stable/adfb50b-forward` with its protected Cloudflare environment; it
  publishes the existing Worker, not a new worker. Cloudflare credentials for
  the GitHub environment must be configured; the workflow never reads private
  Telegram secret values. The Worker deploy must preserve dashboard vars and
  existing secrets.
- Verify existing VPS Telegram health `127.0.0.1:8766/health` reaches HTTP
  200 `status=ready` and matching DB identity **without a restart**, then
  confirm real authorized Telegram delivery/menu/callback under owner control.
  A public `/health` HTTP 200 only proves Worker transport availability;
  it is not Telegram delivery or EDITOR_ONLY readiness.
- On any unknown, remain BLOCKED with original VPS release, Backend, PAPER DB,
  receipts, current Scanner/Robot/Autopilot state and LIVE gates unchanged. Do not
  re-run STOP, launch a second poller, restore the retired Vercel route,
  or fall back directly from VPS to Telegram API. Cloudflare Workers Free has
  resource limits; real polling and photo delivery remain runtime acceptance
  gates.

## Autonomous VPS-local VPN option (owner-approved scope, acceptance pending)

The 09.12.2026 isolated VPS test proved the existing Worker /health through a
temporary Xray 26.11.9 VLESS/REALITY SOCKS route (3/3 HTTP 200). This is not
proof of actual bot delivery or of permanent service operation. See
[#1077 receipt](https://github.com/svobodaXXI/BybitScanner/issues/1077#issuecomment-7566399874).

- Keep the same HTTPS Worker URL, TLS verification, authorization, delivery
  semantics and single getUpdates consumer. The optional
  `BYBITSCANNER_TELEGRAM_GATEWAY_PROXY_URL` configures only Gateway sessions.
  It accepts an authenticated `socks5h://USER:PASSWORD@127.0.0.1:PORT` URL
  with simple URL-safe credentials; unset means the original direct Worker
  route. Invalid/unavailable configured proxy fails closed; no direct fallback,
  no ambient HTTP(S)_PROXY, no new route for Bybit or SSH.
- The independent, explicitly provisioned
  `deploy/telegram_gateway/bybitscanner-telegram-vpn.service` is not a
  trading-runtime unit. Install its exact reviewed bytes only with owner
  authority. Use a digest-verified official Xray binary at
  `/opt/bybitscanner-telegram-vpn/xray`, root-owned and not writable by
  the service. Provision `/etc/bybitscanner/telegram-vpn/xray.json` in a
  root-only directory, mode 0600, with the owner's authorized VLESS profile,
  password-authenticated SOCKS bound only to 127.0.0.1:18769, no UDP,
  exact Worker hostname routed through VLESS and default blackhole.
  DynamicUser and LoadCredential isolate the profile from other processes.
  Never commit, echo or journal credentials. No TUN, default route, firewall,
  DNS, SSH, Worker deployment or trading configuration change.
- Verify unit configuration, listener, public health via the explicit SOCKS
  route and the installed application's PySocks dependency before cutover.
  Keep the local proxy URL in protected machine-local configuration. Activate
  the new client and its explicit proxy URL through the existing separately
  authorized protected release/configuration procedure; do not hot-edit
  installed source, restart trading to test connectivity or change global proxy
  variables. Both Backend/Scanner and Telegram monitoring need the same
  effective value. Do not copy a secret-bearing file to the repo.
- Verify local Telegram readiness plus actual owner command reply, ordinary
  signal photo/buttons, and unchanged PAPER/MIRROR OFF/LIVE/risk/protection
  invariants. HTTP 200 from Worker alone is insufficient. If provisioning fails,
  stop only the newly provisioned VPN unit; do not switch client configuration.
  After cutover, rollback of the explicit proxy setting must use the existing
  authorized release/config procedure, not an automatic direct fallback.
  Preserve the previous Worker URL and existing service state.

## Recovery invariants (unchanged)

- VPS machine-local `/etc/bybitscanner/paper.env` retains `BYBITSCANNER_TELEGRAM_GATEWAY_URL` and private `BYBITSCANNER_TELEGRAM_GATEWAY_SECRET`; never print or screenshot secret values. For direct route diagnosis use `curl --noproxy '*'`; do not revive the old Windows SOCKS route.
- The Gateway is not a trading authority. Preserve Admission, reconciliation, STOP/TAKE, PAPER/LIVE and current protected runtime. `bybitscanner-paper-start.service` is not a Telegram-only health command: resolve its actual entrypoint and obtain separate owner authorization for any runtime transition.
- Use one bounded, separately authorized acceptance operation for text/photo and safe callbacks, with truthful per-stage results. Never automatically replay a confirmed photo or a sealed one-shot delivery; no synthetic orders, SQL edits, or trading restart as a transport test.
- Batch necessary Gateway changes into one approved deployment; if the deployed Worker already supports the required contract, do not redeploy. Keep required CI and release gates. Do not treat GitHub merge or public health as real Telegram acceptance.
- Suspected exposed credentials require separate owner-controlled handling; do not print secret values or claim the historical exposure resolved without evidence.

---

# Telegram Gateway — минимальный маршрут (#684)

**Контракт MVP #684.** Действующая схема и правила восстановления — в верхнем разделе этого README. Отчёт от 30.10.2026 сохраняется только как [историческая запись](../../DOCUMENTS/TELEGRAM_CLOUDFLARE_VPS_PROVEN_ROUTE_20261030.md); он не задаёт текущий маршрут или статус приёмки.

## Цель
Вместо старого Windows SOCKS/SSH-туннеля использовать один HTTPS Gateway на внешней площадке, которая имеет доступ к Telegram API. Торговая логика остаётся на VPS. Telegram не блокирует открытие/закрытие PAPER-сделок и защиту STOP/TAKE.

## Текущий прототип
- Gateway Worker: аутентифицированная отправка текста с inline-кнопками, фото PNG/JPEG с ограничением размера, повторное использование Telegram photo file_id; relay для getUpdates и разрешённых методов меню/ответа на callback.
- Python: opt-in клиент в существующих telegram_bot.py и telegram_monitoring.py. Один существующий getUpdates consumer на VPS; Worker самостоятельно не опрашивает Telegram.
- Секреты только в защищённой конфигурации: GATEWAY_SHARED_SECRET, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID; на VPS BYBITSCANNER_TELEGRAM_GATEWAY_URL и BYBITSCANNER_TELEGRAM_GATEWAY_SECRET. Секреты не помещать в GitHub или журналы.
- При настройке Gateway попытка отправки текста выполняется ограниченно (не более двух запросов с одним event_id). Возможны дубли при потере подтверждения — это допустимо для обычных уведомлений, **не для торговых команд**.
- Необязательные Durable Objects и отдельная SQLite-outbox исключены из MVP. Нет обязательного ручного разбора UNKNOWN.

## Атомарная Telegram-карточка (ожидает deployment / реальную приёмку)

Причина жалобы владельца 31.10.2026: старый Gateway передавал PNG без Unicode caption/keyboard, а потом отдельным сообщением подпись/навигацию. Сообщение другого символа могло вклиниться между ними (на скриншоте ALCHUSDT / WOOUSDT). Это проблема транспорта, а не доказательство неверного сигнала.

Новый `POST /v1/photo-card` принимает multipart `photo` PNG/JPEG (до 2 МБ), `caption` UTF-8 (до 1024 символов) и `reply_markup` JSON с существующей allowlist inline-кнопок; также принимает JSON `file_id`, `caption`, `reply_markup` для репоста архива. Gateway делает **ровно один** вызов Telegram `sendPhoto`; нет отдельного сообщения «Навигация», нет потери связи фото/подпись/кнопки. Только фиксированный авторизованный chat_id. Не добавлять торговые команды, прямой Telegram fallback, новый consumer или перезапись исходного архива.

**Порядок развёртывания обязателен при изменении endpoint:** проверить, что существующий прямой Cloudflare Worker поддерживает новый endpoint; при необходимости отдельно разрешённым штатным выпуском обновить только Worker и подтвердить доступность маршрута без отправки реальных сигналов. **Только потом**, если требуется изменение клиента, выполнять отдельно разрешённый безопасный VPS-релиз. Не переключать несовместимый клиент: он fail-closed по HTTP 404. Старый /v1/photo-upload сохранён для обратной совместимости на время перехода. Не перезапускать Scanner/Robot с открытыми PAPER-позициями без защиты и согласованного переключения. Нельзя считать GitHub CI доказательством доставки в Telegram. После deployment проверить одно реальное фото с подписью и кнопками в **одном message_id**, затем карточку MIRROR/Robot с точным campaign lineage; до этого acceptance открыта.

## Границы и критерии приёмки
1. Выбран и разрешён реальный хостинг. Проверены VPS → конкретный HTTPS endpoint и Gateway → Telegram API. Общий NETWORK_READY с GitHub/Google не заменяет эту проверку.
2. Подтверждена успешная отправка и фактическое получение сообщения владельцем; кнопки и одна безопасная команда работают через авторизованный канал. Не выдавать /health или Telegram API 200 за прочтение владельцем.
3. При временном сбое Telegram выдаёт отдельное NOT_READY и возобновляет работу без перезапуска торговли; не вызывает дополнительного торгового действия.
4. Проверены ограничения получателя, auth, отсутствие прямого fallback при настроенном Gateway, короткие целевые тесты и логирование без токена.
5. Только после успешной приёмки и разрешения владельца менять работающий Telegram service. Backend, Robot, Scanner и PAPER_AUTO не трогать. LIVE запрещён.

Это транспортное решение без гарантий exactly-once доставки; не добавлять сложную state-machine без доказанной необходимости.
