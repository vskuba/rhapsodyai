# LLM — архитектура, мониторинг, вызов моделей

> Как запрос доходит до модели: `node_llm` задаёт набор и приоритет LLM для ноды,
> `ai_thread` разбирает очередь и выдаёт слоты, `AiFrameworkAgent` вызывает провайдера и
> при ошибке переключается на следующую LLM. Журнал вызовов — страница `/admin/llm`.

## Ключевые файлы

| Файл | Роль |
|------|------|
| `.clacoto/core/tools/dev/ai/ai_thread.py` | Главный dispatcher: читает очередь `ai_framework_model`, запускает asyncio-таски |
| `.clacoto/core/tools/dev/ai/framework/ai_framework.py` | Базовый класс `AbstractAiFramework`: `llm_model_get()`, `message_history_save()` |
| `.clacoto/core/tools/dev/ai/framework/ai_framework_model.py` | `AiFrameworkModel` — dataclass запроса (name, prompt, entities_llm, entity_llm_current, thinking_enable, llm_parallel_per_agent_max…) |
| `src/ai/framework/agent/ai_framework.py` | `AiFrameworkAgent` — конкретная реализация: `engine_prepare → engine_run → engine_result_handle`, fallback на следующую LLM при ошибке |
| `src/ai/framework/agent/ai_framework_manager.py` | Создаёт `AiFrameworkModel`, загружает `entities_llm` из БД, строит system-prompt |
| `src/ai/ai_llm.py` | `ai_llm_node_get()`, `ai_llm_image_generate()`, `ai_llm_request_log()`, `ai_llm_speed_get()`, `ai_llm_parallel_per_agent_max_get()` |
| `src/uvicorn/routers/llm/llm.py` | REST API страницы /admin/llm (статистика, список моделей, управление) |
| `data/uvicorn/template/admin/llm.html` | Фронт мониторинга LLM |
| `.clacoto/core/tools/data/queue_/queue_.py` | `queue_get(name)` — простая in-memory `queue.Queue` |
| `migrations/20260101000000_initial_schema.sql` | Схема таблиц `llm`, `node_llm`, `llm_request`, `node` (включая `llm_parallel_per_agent_max`) |

## Схема таблиц

### `llm` — справочник моделей
```sql
id, name (e.g. "openrouter/gpt-4o"),
input_type        -- типы входа через запятую: "text", "image", "text,image"
output_type       -- типы вывода через запятую: "text", "image", "text,image"
reasoning_disable -- 1 — не передавать модели размышления (см. 20260826173000)
chunk_size        -- JSON-кеш скорости: {"10": 7000, ...}
chunk_size_refresh_at
```
Колонок `provider`, `api_key`, `api_url` в таблице **нет**: провайдер определяется
по префиксу `name` (см. «Провайдеры LLM» ниже), а адрес и ключ приходят из
окружения — `<PROVIDER>_API_URL` / `<PROVIDER>_API_KEY`, у `gx10` — свои на каждый
размер (`GX10_<SIZE>_API_URL` / `GX10_<SIZE>_API_KEY`).

### `node_llm` — привязка LLM к ноде (M:N с приоритетом)
```sql
node_id, llm_id,
position       -- порядок приоритета (меньше = выше)
rate_limit_at  -- NULL или NOW() при ошибке → опускает модель в конец сортировки
code_error     -- последний код ошибки (429, 401, 503…)
```

### `node` — агентская нода
```sql
id, name, position, migration_file, is_catchall,
llm_parallel_per_agent_max  -- 1–5, DEFAULT 1
```
`is_catchall=1` — фоллбэк-нода для агентов без своей ноды.

### `llm_request` — журнал запросов (TTL = 7 дней)
```sql
id, llm_id, user_id, node_id, status_code, duration_ms, prompt_length, error, created_at
```
Используется для метрик на странице /admin/llm и пересчёта `chunk_size`.

## Цепочка вызова LLM

```
HTTP-запрос / Telegram
       │
       ▼
framework_model_create()          ← AiFrameworkManager
  - загружает entity_agent из БД
  - вызывает ai_llm_node_get(node_id, output_type='text') → entities_llm
  - entity_llm_current = entities_llm[0]  (первая по приоритету)
  - llm_parallel_per_agent_max = ai_llm_parallel_per_agent_max_get(node_id)
  - кладёт AiFrameworkModel в queue_get('ai_framework_model')
       │
       ▼
ai_thread_framework_run()         ← .clacoto/core/tools/dev/ai/ai_thread.py (единственный asyncio-таск)
  - get_nowait() из очереди
  - считает активные слоты агента: async_task_running.get(name, [])
  - если len(running) < parallel_max → берёт следующую свободную LLM → запускает новый слот
  - если все слоты заняты → requeue; TTL=60с, после — дроп с on_complete('')
       │
       ▼
AiFrameworkAgent.framework_run()  ← src/ai/framework/agent/ai_framework.py
  - engine_prepare() → llm_model_get() → строит pydantic-ai Agent с entity_llm_current
  - engine_run()     → agent.run(user_prompt, …)   ← реальный HTTP к LLM API
  - engine_result_handle()
  - ai_llm_request_log(status=200, duration_ms)
  - on_complete(response.text)
       │
       ▼  при ошибке 429/401/402/413/500/503
  - rate_limit_at = NOW() в node_llm для проблемной модели
  - entity_llm_current = entities_llm[current_idx + 1]  (следующая по приоритету)
  - continue (повторный цикл с новой LLM)
```

## Текущая параллельность

`async_task_running: dict[str, list[tuple[asyncio.Task, int]]]`  
Ключ: имя агента. Значение: список `(task, llm_id)` активных слотов.

**Что параллельно:** агенты с разными именами — да.

**Что сериализовано:** один агент ограничен `llm_parallel_per_agent_max` слотами (по умолчанию 1). Каждый параллельный слот уходит на _другую_ LLM по приоритету (перебирает `entities_llm`, исключая уже занятые `llm_id`).

По завершении задачи (`_async_task_done_callback`): убирает конкретный `task` по идентичности (`t is not task`).

**LLM внутри одного слота:** строго последовательно, фоллбэк при 429/503.

## Выбор LLM (приоритет)

```sql
SELECT l.* FROM llm l
JOIN node_llm nl ON l.id = nl.llm_id
WHERE nl.node_id = %s
ORDER BY nl.rate_limit_at ASC, nl.position ASC
```

Модели без ошибок (`rate_limit_at IS NULL`) → первыми.  
При ошибке → `rate_limit_at = NOW()` → уходит в конец.

### Фильтрация по типу

`ai_llm_node_get(node_id, output_type='text')` — возвращает только LLM, у которых `output_type` содержит нужный тип (поле `llm.output_type`, значения через запятую: `text`, `image`).

`ai_llm_filter_by_type(entities_llm, output_type='image')` — аналогичная фильтрация уже загруженного списка.

### Пин агента (`agent.llm_id`)

Колонка `agent.llm_id` — модель по умолчанию конкретного агента. `ai_llm_pin()` ставит её
первой в уже собранный список (устойчивая сортировка), порядок ноды при этом не теряется:
следующая за пином модель остаётся подстраховкой по обычному порядку. `NULL` — как раньше,
первая по ноде. Пина нет в списке ноды (отфильтрован типом, снят с ноды) — список не
трогается, в лог идёт предупреждение. ⚠ В лог, а не в «Ошибки» журнала: тот слушает
ERROR (`journal.md`), а фоллбэк на порядок ноды — заявленное поведение, не сбой.
Вызывается из `framework_model_create()`. На странице `/admin/agent` — select
«LLM default» с тем же списком моделей, что берёт движок, и значением «Нет», когда
пина нет.

⚠⚠ **«Какая модель ответит» читается из `entity_llm_current`, а не из `entities_llm[0]`.**
С пином это разные модели, и всё, что мерит по модели — таймаут фазы, скорость,
подпись в трассе, — обязано спрашивать `framework_model.entity_llm_current`. На этом
уже спотыкались: `planning_phase` брал срок фазы из `entities_llm[0]`, и агент с пином
медленнее первой по ноде срывался по таймауту, не успев ответить.

## Провайдеры LLM

Определяются по префиксу имени модели (`name.lower().startswith(provider + '/')`).  
Список провайдеров в `LLM_PROVIDERS` (`src/ai/ai_llm.py`) и в `mapping_providers` (`ai_framework.py`):

| Префикс | Провайдер | Env-переменные | Особенности |
|---------|-----------|----------------|-------------|
| `openrouter/` | OpenRouter | `OPENROUTER_API_URL`, `OPENROUTER_API_KEY` | `OpenAIChatModel` |
| `claude/` | Anthropic | `CLAUDE_API_URL`, `CLAUDE_API_KEY` | `OpenAIChatModel` |
| `ollama/` | Ollama (local) | `OLLAMA_API_URL`, `OLLAMA_API_KEY` | `OpenAIChatModel` |
| `gemini/` | Google Gemini | `GEMINI_API_URL`, `GEMINI_API_KEY` | `GoogleModel` / `GoogleProvider` |
| `groq/` | Groq | `GROQ_API_URL`, `GROQ_API_KEY` | `OpenAIChatModel` |
| `mistral/` | Mistral | `MISTRAL_API_URL`, `MISTRAL_API_KEY` | `OpenAIChatModel` |
| `huggingface/` | HuggingFace | `HUGGINGFACE_API_URL`, `HUGGINGFACE_API_KEY` | `OpenAIChatModel` |
| `cerebras/` | Cerebras | `CEREBRAS_API_URL`, `CEREBRAS_API_KEY` | `OpenAIChatModel` |
| `openai/` | OpenAI | `OPENAI_API_URL`, `OPENAI_API_KEY` | `OpenAIChatModel` |
| `gx10/` | vLLM на GX10 (192.168.1.2:8080) | `GX10_API_URL`, `GX10_API_KEY` | `OpenAIChatModel` + `ModelSettings(extra_body={"chat_template_kwargs": {"enable_thinking": ...}})` |

`gemini` — единственный, кто использует `GoogleProvider`/`GoogleModel`. Остальные — `OpenAIProvider`/`OpenAIChatModel`.

HTTP-клиент: `httpx.AsyncClient(timeout=60s, connect=10s)` с хуками логирования запроса/ответа.

### ⚠⚠ Anthropic (`claude/`): две разные двери в один сервис

Модель зовётся OpenAI-совместимой ручкой `/v1/chat/completions` — то есть как любой
сосед по таблице, через `OpenAIChatModel`. Но у Anthropic рядом живёт **родная** ручка
`/v1/messages` с другим договором, и из-за соседства две вещи ведут себя не как у всех:

| Что | Как здесь |
|---|---|
| `CLAUDE_API_URL` | **обязательно с `/v1`** — `https://api.anthropic.com/v1`. Провайдер клеит путь к адресу; без хвоста запрос уходит на `/chat/completions` и отвечает 404 |
| Заголовок `anthropic-version` | обязателен **на каждом** запросе. Вызову модели его ставит клиент pydantic-ai, а вот пингу панели (`GET /models`) приходится ставить руками — `LLM_PING_ANTHROPIC_VERSION` в `routers/llm/llm.py` |
| Ключ в заголовке | `Authorization: Bearer` (как у соседей) и `x-api-key` (родной) равноправны на `/v1/models`. А вот ключ подписки (`sk-ant-oat01…`) годится **только** второй двери и только из Claude Code |

⚠ Пинг и вызов проверяют **разные** двери: зелёный пинг говорит, что ключ жив и адрес
верен, но он ходит на `/v1/models`, а модель отвечает на `/v1/chat/completions`. Красный
пинг при рабочей модели поэтому возможен — так и всплыл отсутствующий `anthropic-version`.

⚠⚠ **Подписка Pro ключа к API не даёт.** `api.anthropic.com` оплачивается кредитами
Console отдельно от подписки; на ключе без кредитов ответ — **400** с текстом «credit
balance is too low». Это важно, потому что 400 **нет** в списке кодов фоллбэка
(`ai_framework.py`: 401, 404, 429, 413, 402, 503, 502, 504, 500) — кончившиеся деньги
не уводят ход на следующую модель и не метят `rate_limit_at`, а роняют прогон.
Токен подписки (`sk-ant-oat01…`) подставить вместо ключа нельзя: он проходит проверку
подлинности, но режется в 429 на прямом вызове API — заслон поставлен намеренно.

⚠ `reasoning_disable` на этой модели **ничего не делает** при pydantic-ai 1.x: ключа
`thinking` в `ModelSettings` там нет, и `thinking_settings` честно возвращает пустые
настройки (её докстринг это оговаривает). Не поломка, но и не рычаг — у Opus 5
размышления включены по умолчанию, и погасить их отсюда пока нечем.

### Сырой путь: запрос мимо pydantic-ai

У стратегии есть вторая пара методов — для тех, кто модель не собирает, а просто
стучится в неё обычным HTTP. Такой вызов один: пинг моделей пула
(`team_llm_ping`), которому от сервиса нужен лишь код ответа.

| Метод / поле | Что даёт | Умолчание |
|---|---|---|
| `raw_endpoint(model_name)` | `(base_url, api_key)` для запроса | `<СЕРВИС>_API_URL` / `<СЕРВИС>_API_KEY`; gx10 переопределяет — адрес свой на каждый размер |
| `raw_body_no_thinking()` | поля тела, глушащие размышления | `{}` — способ неизвестен, ничего не пишем |
| `local` | модель считает на нашем железе | `False`; `True` у `gx10` и `ollama` |

`local` существует ради пинга: у локальной одна карта на все роли, и проверка живости
отняла бы у неё то самое время, ради которого затевалась. Признак стоит на стратегии,
а не в атрибутах строки `llm`, потому что моделей пула в этой таблице нет — они живут
в каталоге оболочки.

Способ гасить размышления у каждого свой, и в сыром запросе единый ключ `thinking`
не работает — его переводит pydantic-ai, а здесь её нет:

| Сервис | Поле | Проверено |
|---|---|---|
| `gx10` | `chat_template_kwargs.enable_thinking = false` | без него `content` пуст, весь бюджет ушёл в `reasoning_content` |
| `openrouter` | `reasoning.enabled = false` | без него `content: null` и полный `reasoning`; с ним «Pong» за 820 мс |
| остальные | — | `{}`: выдуманное поле даст 400, и живая модель попадёт в мёртвые по вине проверки |

Стратегию по имени модели без сборки самой модели отдаёт
`ai_provider_registry_get(name)`; незнакомый сервис — `None`, а не отказ: решение,
что с этим делать, принимает вызывающий.

### GX10 и `thinking_enable`

`gx10` поддерживает режим "thinking" через `extra_body`. Флаг `framework_model.thinking_enable: bool = False` (поле `AiFrameworkModel`) передаётся в `ModelSettings`. Включается при создании `AiFrameworkModel` если агент поддерживает thinking.

### GX10 и GBNF-грамматика

`framework_model.gbnf_grammar: str` (поле `AiFrameworkModel`) — непустой строкой
уезжает в `extra_body['grammar']`, и `enable_thinking` при этом принудится `false`:
reasoning-блок в грамматику не влезает, и с размышлениями нода возвращает пустой
`content` (замер на ноде). Просьбу собирает вызывающий, не провайдер: workflow-шаг
`return_response_llm` — из чипсов ответов через `ai_gbnf_enum_grammar`
(`.clacoto/core/tools/dev/ai/ai_gbnf.py`). Поле понимает только llama.cpp; остальные сервисы его
не получают — ответ свободный.

## Генерация изображений — `ai_llm_image_generate()`

**Файл:** `src/ai/ai_llm.py`

Два пути:
- `gx10/...` → **ComfyUI** (`GX10_COMFYUI_URL`, по умолчанию `http://192.168.1.2:8188`). Использует Flux.1 Dev через workflow. Параметры модели: `GX10_COMFYUI_UNET`, `GX10_COMFYUI_CLIP1`, `GX10_COMFYUI_CLIP2`, `GX10_COMFYUI_VAE`.
- Остальные провайдеры (`openai/`, `openrouter/`) → OpenAI Images API (`/v1/images/generations`), параметр `size`.

## Параллельность LLM (`llm_parallel_per_agent_max`)

### Настройка

- Колонка `node.llm_parallel_per_agent_max` (1–5, DEFAULT 1) — в `migrations/20260101000000_initial_schema.sql`
- UI: select 1–5 в форме редактирования ноды (`/admin/node`)
- `ai_llm_parallel_per_agent_max_get(node_id)` в `src/ai/ai_llm.py` читает значение ноды; если `node_id=None` — берёт is_catchall-ноду

### Как работает

`async_task_running: dict[str, list[tuple[asyncio.Task, int]]]`

При поступлении запроса:
1. `running = [(t, lid) for t, lid in async_task_running.get(name, []) if not t.done()]`
2. Если `len(running) < parallel_max` — берём первую LLM из `entities_llm`, чей `id` не в `used_llm_ids`, делаем `copy.deepcopy(framework_model)`, запускаем `asyncio.Task`
3. Если все слоты заняты → requeue (TTL=60с → дроп с `on_complete('')`)

По завершении: `_async_task_done_callback` удаляет `task` из списка по идентичности объекта.

## Мониторинг (страница /admin/llm)

- **Файл роутера:** `src/uvicorn/routers/llm/llm.py`
- **Шаблон:** `data/uvicorn/template/admin/llm.html`

Что показывает:
- Список LLM с provider, статусом `rate_limit_at`, `code_error`
- Таблица `llm_request` за последние 7 дней: запросов/ошибок/avg_ms по модели
- Метрика `chunk_size` — рассчитанный оптимальный размер блока текста для ~10-секундного ответа

### `GET /llm/usage/stats` — сколько потрачено, и кто ещё это читает

Отдаёт разбивку по учётке и модели за `days` дней: `requests`, `errors`,
`tokens_input`, `tokens_output`. ⚠ `days` клампится до **7** — дольше `llm_request`
записей не хранит.

⚠ **Ноду можно назвать именем** (`?node=Dating`), а не только номером
(`?node_id=2`). Заведено для соседних проектов: DatingAi адресует ноды по имени
везде, где к нам обращается (`POST /agent/create` принимает `node`), и номер ему
взять негде — читать список нод его служебной учётке не положено, а зашить `2` в
чужой код значило бы сломать его при первом переносе базы. Имя разрешается здесь,
где список нод и так под рукой.

⚠ **Незнакомое имя даёт пустую статистику, а не 404.** «Такой ноды нет» и «за
неделю ничего не считалось» для читающего одно и то же, а отказ заставил бы
страницу отличать их без надобности.

⚠ **Фильтр по `llm_request.node_id`, а не по текущему списку моделей ноды.**
`node_llm` может делить одну модель между нодами, так что «модель числится за
нодой» не значит «запрос был сделан под этой нодой».

Читает эту ручку не только страница `/admin/llm`: у DatingAi на вкладке
«Статистика» показаны запросы и токены — считает их только эта установка, и второй
копии быть не должно. Отсюда `llm:view` у его служебной учётки (`auth.md`).

**`ai_llm_speed_get(llm_id, target_seconds=10)`** — возвращает `{chars_per_ms, avg_ms, chunk_size, n}`.  
Кешируется в `llm.chunk_size` (JSON, ключ = `str(target_seconds)`) на 15 минут (`CHUNK_SIZE_REFRESH_MINUTES`).  
При отсутствии данных — дефолт `chars_per_ms=1.5`, `chunk_size=max(5000, 1.5 * target * 1000 * 0.7)`.
### Вкладка GX10 (локальные LLM на отдельной машине)

GX10 — машина с systemd-сервисами llama.cpp (`llama-qwen-large/small/vl.service`) и ComfyUI.
uvicorn ходит на неё по SSH и показывает: статус/автозапуск/память каждого процесса и RAM хоста.

- **Роутер:** `src/uvicorn/routers/gx10.py` — `GET /api/gx10/status`, `POST /api/gx10/control`
- **Права:** `gx10:view` / `gx10:control` (в `auth_permission.py`); у `admin` и `qa` — полный набор
- **Конфиг:** `GX10_HOST`, `GX10_PORT` (дефолт 22), `GX10_USERNAME`, `GX10_PASSWORD` — в `.env(.local)`.
  Пусто — вкладка показывает «не настроен», SSH не используется
- **Транспорт:** `sshpass -e ssh ...` — пароль в `SSHPASS` (не argv); образ собирают с `openssh-client` + `sshpass`
- **Кэш статуса:** 3 сек (TTL + лок): поллинг фронтенда 3 сек, но SSH-снапшот — не чаще 1/3 сек;
  после `POST /control` кэш сбрасывается
- **Ошибки:** 502 — SSH/система (текст stderr, напр. «Permission denied», «Unit not found»);
  503 — нет конфига; 400 — неизвестный unit/action
- **Управление через sudo:** команды `POST /control` идут как `sudo systemctl ...` — polkit для
  непривилегированного пользователя требует интерактивной аутентификации. Обязательное
  sudoers-правило: в `/etc/sudoers.d/gx10` — `<USER> ALL=(root) NOPASSWD: /bin/systemctl`
- **Новый сервис** — одна строка в `GX10_SERVICES` (фронтенд рисует список из ответа API)
- **Адрес сервиса:** колонка «Адрес» — `GX10_HOST` + порт из `ExecStart` юнита
  (`--port N`), ссылкой на `http://host:port`. Порт приходит отдельной строкой
  `P <unit> <port>`: шестым полем строки `S` он встал бы на место пустого
  `MemoryCurrent` у остановленного юнита. Нет `--port` (или юнита нет на машине) —
  в колонке прочерк. `--host 0.0.0.0` из юнита не показываем: адрес для подключения —
  тот, по которому мы сами ходим
- **UI:** селект автообновления 1/3/7 сек (дефолт 3, как на «Мониторинге»); кнопки по состоянию —
  Start/Enable недоступны у запущенного и включённого, Stop/Disable — у остановленного и выключенного;
  на время исполнения команды в кнопке — спиннер (`.gx10-spinner`), подпись возвращается при ошибке;
  последняя открытая вкладка запоминается в `localStorage` (`llm_tab`) и восстанавливается
  при перезагрузке — тот же паттерн, что на странице задач (`task_phase`)
- **Локаль:** `free` вызывается как `LC_ALL=C free -b` — на GX10 заголовки по локали («Память:»),
  парсер ищет строку `Mem:`

## ⚠⚠ `/llm/status` — ручка, которая однажды положила прод

Страница `/admin/llm` опрашивает эту ручку автообновлением, и до 2026-09-29 умолчание
было **раз в секунду**. Сама ручка сбрасывала просроченные ошибки моделей:

```sql
UPDATE node_llm SET rate_limit_at = NULL, code_error = NULL
 WHERE rate_limit_at IS NOT NULL AND rate_limit_at < NOW() - INTERVAL ? SECOND
```

Индекса по `rate_limit_at` не было: `EXPLAIN` отвечал `rows: 41` — просматривались **все**
строки, а при `REPEATABLE-READ` просмотренное запирается next-key-замками. То есть замок
брался на всю таблицу, **каждую секунду и вхолостую**: модель в ошибке — исключение, а не
норма.

Чем кончилось: запросы наложились друг на друга, встали в очередь за замком
(`innodb_lock_wait_timeout` — 50 с), заняли весь пул соединений, и вместе с ними встало
всё, что ходит в базу — вход в панель, вызовы LLM, работа соседнего проекта. Ошибок в
логах не было ни одной: исчерпанный пул не роняет запрос, а ждёт.

Починено втроём, и каждая правка нужна:

| Что | Где | Зачем |
|---|---|---|
| `SELECT COUNT(*)` перед `UPDATE` | `routers/llm/llm.py` | `SELECT` замков не берёт, а сбрасывать почти всегда нечего |
| индекс `idx_node_llm_rate_limit` | `20260929152454` | `rows: 41 → 1`: настоящий `UPDATE` трогает свои строки, а не всю таблицу |
| умолчание автообновления 1 с → 3 с | `admin/llm.html` | опрашивать базу раз в секунду ради страницы, на которую смотрят минутами, незачем |

⚠ Одной правки мало ни в каком сочетании: первая убирает холостой замок, но не замок по
делу; индекс не отменяет транзакции на каждый тик; редкий опрос лишь отодвигает порог.
