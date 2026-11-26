# AqylMed deployment

- URL: https://aqylmed.185.174.255.58.sslip.io
- Server: Contabo, shared with Nomad Onym.
- SSH: `root@185.174.255.58`, existing local SSH key.
- Deployment directory: `/opt/aqylmed`.
- Separate Docker Compose project: `aqylmed`.
- Host Nginx proxies HTTPS to `127.0.0.1:8081`.
- Certificate renewal: existing Certbot timer.
- Server-only secrets: `/opt/aqylmed/.env`; never commit or print them.
- Local administrator credentials: `/home/nurym/.local/share/aqylmed/deployment-access.txt` (mode 0600).
- A new empty production database was created; local consultations and recordings were not imported.

## Production-specific build

The server Dockerfile installs both `requirements.txt` and `requirements-whisper.txt`.
The server Compose file limits the app to 4 GiB RAM and 2 CPUs, and PostgreSQL to 512 MiB.
The speech model lives in `/opt/aqylmed-models/large-v3-turbo`, mounted read-only at `/srv/models`.
`FASTER_WHISPER_MODEL=/srv/models/large-v3-turbo`, CPU/int8, batch size 1,
2 CPU threads, and 1 concurrent processing job. As of 2026-11-26, LLM_PROVIDER=disabled; the Oylan key has been removed from the active configuration at the user’s request.
Do not overwrite the server Compose/Dockerfile with the local development versions without retaining these settings.

## Operations

```bash
cd /opt/aqylmed
docker compose ps
docker compose logs --tail=100 app
docker compose exec -T app python -m app.cli check-config
docker compose up -d --build
```

Database, uploaded audio, and model cache use persistent volumes. Do not run
`docker compose down -v`: it deletes persistent application data.

## Email authentication setup

The application supports email login codes, email verification, password recovery,
and password-change notifications. SMTP now checks TLS certificates explicitly and
supports either STARTTLS (`SMTP_STARTTLS=true`, usually port 587) or direct TLS
(`SMTP_SSL=true`, `SMTP_STARTTLS=false`, usually port 465).
Unencrypted SMTP is rejected in production.

SMTP is NOT activated yet: a sender account and credentials must be supplied.
Private local input file: `/home/nurym/.local/share/aqylmed/smtp.env` (0600).
The current administrator address `admin@aqylmed.local` must be replaced with a real
mailbox before enabling email login codes. Verify delivery to that mailbox first.
Only then set `TWO_FACTOR_ENABLED=true`, `EMAIL_VERIFICATION_REQUIRED=true`, and
`EMAIL_NOTIFICATIONS_ENABLED=true` in the server environment and recreate the app.
Keep `PASSWORD_RESET_URL` pointing to the actual public HTTPS URL with `/#/reset`.

Validation on 2026-11-23: 16 focused SMTP/auth tests passed. Outbound port 587 is
reachable for Gmail and Brevo. Certbot timer is active; the current AqylMed
certificate expires 2027-02-21. Actual email delivery is pending SMTP credentials.

## Doctor accounts (2026-11-24)

Administrators create doctors in Administration → Users with the doctor's email
(login), full name, password and optional specialty. The role defaults to doctor.
The form can generate a cryptographically random password and displays login
information once for manual handoff. It does not send passwords by email or store
plaintext passwords. Refreshing/closing the result removes it from the UI.
Email confirmation is sent only when the existing verification setting is enabled;
SMTP is still required for that flow. Creating accounts is restricted to admins.
Validation: 19 admin/auth tests and 9 interface/recorder tests passed. The VPS
update replaces only usersTab in app/static/app.js and rebuilds the app image,
retaining its server-specific Dockerfile, Compose file, environment and volumes.

Doctor access remains scoped to their own consultations (including audio,
dialogue edits, generation, confirmation, export and uploaded Word templates).
Other doctors' consultations return 404 and are excluded from the list.
Administration/financial endpoints remain admin-only (403 for doctors).
On 2026-11-24 the uploaded template API, service and UI were deployed to the VPS.
34 consultation/auth/template tests passed; 1 skipped. Deployment used an image
layer over the existing app image because Docker Hub was unreachable. Server
source files also contain the changes for later normal rebuilds.

2026-11-25: automatic unmarked DOCX filling deployed (uploaded_template_service,
app.js and index.html cache version). Existing explicit placeholders remain
supported. Original paragraphs and table cells are preserved; values are appended
to existing destinations selected by the model, with validated paragraph IDs.
37 focused Python tests passed, 1 skipped; 9 JS tests passed. A synthetic Oylan
smoke correctly filled patient name/complaints and marked absent allergy data as
unspecified. No real patient data was sent for this smoke test.
Backup image: aqylmed-app:before-smart-template-20261125; source backups:
/opt/aqylmed-template-backup-20261125. Environment and volumes unchanged.

2026-11-25 template fix: merge multiple inferred values addressed to one paragraph,
retain rejection of unknown IDs, prefer compact paragraph-key maps in LLM schema.
Oylan JSON parsing now preserves literal newline/tab characters within strings,
then applies the same Pydantic validation; malformed/truncated data still rejected.
Full suite: 124 passed, 1 skipped. Live synthetic tests reproduced invalid JSON
from literal newlines; the next live run reached the model output-token limit.
Thus live reliability of larger templates is not yet verified. Sending the user's
пользовательского Word-бланка to Oylan was blocked by approval review; consent requested.
No real consultation text was submitted during this investigation.

2026-11-25: template generation now processes at most 8 fields/body paragraphs
per request, with two neighboring paragraphs of read-only context. An incomplete
response at the output limit splits only that part in half (down to one item).
Full validated JSON is no longer rejected solely by Oylan's token counter.
Each completed/known billed failed request is recorded immediately; budgets are
checked before subsequent requests. DOCX is returned only after all parts succeed.
Guards: 80 calls, no new call after 900 seconds, 2048 requested output tokens per
call. A single-field failure remains an explicit error, not a partial document.
Nginx timeout 1200s applies only to /api/consultations/{id}/fill-template; other
locations retain their original timeout. Template UI explains multi-part waiting.
Synthetic Oylan smoke (11 paragraphs) passed in 4 calls, including one output-limit
split: 3334 input / 2742 output tokens. User DOCX and real consultations were not
sent for this test. Backup: /opt/aqylmed-batches-backup-20261125 and image
 aqylmed-app:before-batches-20261125. Secrets, volumes and CPU/model settings retained.

2026-11-25 connection/resume update: Oylan connection-establishment failures
(ConnectError/ConnectTimeout only) retry up to three times. Requests that may
already have been sent are never automatically repeated. Logs record exception
class and setup/generation stage without response bodies or secrets. Template
parts are cached in process memory for up to 30 minutes (16 sessions maximum),
keyed by owner/consultation, input DOCX hash, full facts, locale and provider/model.
Expired entries are pruned on access; restart clears them. No disk files or
patient database changes are made by this cache. Identical completed chunks and
known split decisions are reused; only new calls incur new usage records.
132 tests passed, 1 skipped. A VPS models check succeeded, but a subsequent
synthetic generation failed with a transport error after 8 seconds; this is not
proof of a 180-second generation timeout. New logs distinguish these cases.

2026-11-25: structured-output recovery for uploaded Word templates.
- Added typed invalid-JSON/schema errors carrying billable usage. Template batches now
  split on these errors as well as output limits. An isolated field gets at most one
  additional attempt with a 4096-token allowance; network errors are not replayed.
- Oylan sometimes emits lengthy reasoning despite thinking_enabled=false. Added a
  direct no-thinking instruction, but this is a hint, not a provider guarantee.
- Reject JSON examples embedded in unfinished reasoning; only a complete JSON response,
  optionally fenced or after an explicit closed thinking block, is accepted.
- Kept cache, ownership isolation, per-call budget checks and accounting. No fabricated
  fallback values or partially generated Word file are returned on terminal failure.
- Validation: 137 tests passed, 1 skipped. Synthetic live tests reproduced reasoning
  loops and a false empty result before strict parsing. Actual Dariya DOCX was not sent
  externally; explicit permission for that diagnostic test remains pending.
- Rollback image: aqylmed-app:before-json-recovery-20261125. Source backup:
  /opt/aqylmed-json-recovery-backup-20261125. Only three backend files updated.
Final synthetic live check on the new adapter completed: 11 requests, 8,353 input /
13,291 output tokens. The resulting DOCX contained the expected synthetic patient
name and cough complaint. This demonstrates bounded recovery, not reliable provider
latency or correctness on arbitrary medical forms. Several generations still spent
~2,600 tokens on reasoning despite no-thinking settings; the isolated-field retry
recovered that run. No actual patient/template contents were used in this live check.

2026-11-25, follow-up after the user reported the template still failing:
- Confirmed production POST /api/consultations/4/fill-template returned 502 twice.
- User explicitly authorized sending the structure of пользовательского Word-бланка and
  consultation 4's saved dialogue to Oylan for this diagnostic work.
- Investigated official /api/v1/api/docs/assistant_create/ and
  /api/v1/api/docs/assistant_interactions_create/. Streaming responses have chunk and
  complete/model_message events; usage can require total minus prompt calculation.
- Streaming with thinking disabled produced files quickly but semantic inspection
  found copied template options and misplaced values. These outputs are NOT verified
  medical documents and were not delivered or deployed. Thinking-enabled streaming
  still hit output limits. This experiment was backed out of the working adapter;
  copies are under /tmp/aqylmed-stream-investigation for investigation only.
- Confirmed local validation defects: empty values for skipped headings rejected an
  entire response; empty body paragraphs could receive unrelated values; bare pN maps
  were rejected despite having valid identifiers. Local fixes and regressions remain
  in uploaded_template_service.py; not deployed pending a successful real test.
- Testing stopped when Oylan returned HTTP 402 (insufficient account tokens). The
  registered live template test calls (usage_record IDs 43–92, consultation 4) total
  50 calls, 79,076 input + 21,929 output tokens (101,005 total). This excludes separate
  small adapter probes. No dollar cost can be established: Oylan pricing is not set.
- Production image remains 768eb0766941; no experimental streaming code deployed.
  Existing clinical records were not changed; only usage records were added.
- Issue remains unresolved end-to-end. Further live verification needs available
  Oylan tokens or explicit approval for a different provider and the same data.

## Clinic provisioning (2026-11-26)

`python3 scripts/manage_clinics.py` now creates independent Compose stacks, each with PostgreSQL, migrations, bootstrap administrator, unique JWT secret and audio storage. See [clinics.md](clinics.md). No web provisioning endpoint is exposed and the existing database is not repurposed. New clinics start with AI disabled and no inherited API keys. External HTTPS domains must be configured separately.

The main deployment was rebuilt with explicit disabled-provider support. Local web service was restarted with the same setting. Main health check passed and its five consultations were retained. No Oylan requests were made for this work.

Validation: two temporary clinic stacks on ports 18161/18162 passed fresh PostgreSQL migrations, administrator login with a password containing `$` and `#`, cross-clinic JWT rejection, independent user lists, persistence across repeated start, and isolated writable audio volumes. Both temporary stacks and their volumes were removed afterwards. Local focused suites: 31 passed; 48 passed / 1 skipped (overlapping tests).


## Clinic interface (2026-11-26)

Enabled after explicit owner approval: Admin → Clinics, restricted to owner account ID 1. The host systemd service `aqylmed-clinic-manager` accepts only restricted operations via a private UID-10001 Unix socket; the main app alone mounts the socket directory read-only. No Docker socket is mounted into the app. Other admins cannot change the owner's account. New clinics inherit no platform access or API keys.

Form fields: clinic name/code, initial administrator email/password, optional automatic port and public domain. Provisioning runs in a background thread with persisted status, retry and audit events. One provisioning job at a time. A domain needs an A record to the server; the manager can configure a new owned Nginx vhost and request HTTPS. Live public-domain issuance was not exercised during this test; DNS rejection was tested. Existing domain/database credential editing remains outside this UI.

Validation: 38 focused Python tests and 8 UI regression tests passed; the new form was inspected in a browser against an isolated demo. A disposable non-public clinic was created through the real authenticated owner API, migrated, logged into, and verified to have no platform capabilities and disabled AI. All its containers, volumes and credentials were then removed. Main health check passed; all five consultations remain. No Oylan requests were made.


## Clinic-bound user creation (2026-11-26)

Installed owner-only POST /api/admin/clinics/{slug}/users and clinic selection in the Users form. The host broker selects exactly one running app container by Compose project/service labels and executes a fixed trusted bridge with JSON on stdin. The bridge reuses the clinic's existing user-creation validation and email-verification rules with its own SessionLocal. It accepts no database URL or arbitrary command. Passwords are absent from arguments, API responses and audit metadata. The central owner audit and the target clinic audit both record creation.

Validation: 36 focused Python tests passed / 1 skipped, then all 4 dedicated clinic-user tests passed; 8 UI regression tests plus the clinic-selection submission test passed. A disposable private clinic was provisioned through the real owner API, a doctor was created through the new endpoint, and login succeeded only in that clinic. Main DB had no duplicate account; cross-clinic token and administrator access were rejected. Temporary resources were removed and main health remained healthy. Oylan remained disabled and was not called.

### Gemini и Word-шаблоны — 26.11.2026

С согласия владельца включён Gemini (`gemini-2.5-flash`) в основном приложении и Adam Clinic. Ключ хранится только в серверных `.env` с правами 0600; Oylan отключён. При обработке диалоги и структура бланков передаются Google Gemini.

Исправлена несовместимость свободных JSON-словарей шаблона с Gemini Developer API: схема теперь содержит точные ключи текущей части бланка. Поддерживаются метки и обычные таблицы без меток. Ошибки структурированного вывода Gemini учитывают расход токенов и обрабатываются механизмом дробления/повтора частей.

Проверено: 40 автоматических тестов; два синтетических бланка с реальным Gemini локально и из production-контейнера. Оба DOCX сформированы, отсутствующая температура помечена «Не указано». Проверка `/api/health` успешна для основного приложения и Adam Clinic. Реальные записи пациентов для этих проверок не отправлялись.

### Сбой на пользовательского Word-бланка — 26.11.2026

При воспроизведении с приёмом №4 Google вернул HTTP 429 RESOURCE_EXHAUSTED: исчерпана бесплатная суточная квота gemini-2.5-flash (20 запросов на проект/модель), retryDelay около 23 часов. Реальный документ в этом прогоне не сформирован. Это отличается от успешных синтетических проверок выше.

Gemini теперь получает до 100 абзацев за вызов (ранее 8), с лимитом вывода 8192 токена и сохранением дробления при ошибках структурированного ответа. При суточной квоте немедленные повторы не выполняются; интерфейс получает понятное объяснение вместо общей ошибки. 42 автоматических теста прошли, включая бланк из 82 абзацев за один вызов и обработку дневной квоты. Полная проверка с реальным API большого бланка ожидает восстановления квоты.

## Администрирование — 26.11.2026

Создана iClinic с HTTPS, своей БД и аудиотомом. Секреты вне репозитория. В основной системе и обеих клиниках установлены редактирование пользователей, названия клиники, перевод врача без переноса приёмов и 50 специальностей. Проверки: 173 Python-теста прошли, 1 пропущен; 9 UI-тестов прошли. Все три приложения healthy. Новая клиника не наследует API-ключи, ASR и SMTP; они подключаются отдельно.
