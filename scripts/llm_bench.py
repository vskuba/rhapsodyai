#!/usr/bin/env python3
"""Замер OpenAI-совместимого сервера LLM на наших задачах: скорость, параллельность,
prefill, tool calls, зрение, имена модели. Только стандартная библиотека.

Зачем свой, а не бенч автора рецепта: тот гоняет кодовый промпт при temperature 0,
и жадное декодирование само поднимает приём черновика спекулятивного декодинга —
скорость выходит вдвое выше живой. Здесь разнородные промпты (русский, код, JSON,
перевод, рассуждение) и живое сэмплирование (temperature 0.7, top_p 0.95).

Запуск (ключ — из GX10_API_KEY или --key):
  python3 scripts/llm_bench.py --url http://192.168.1.4:8081/v1 --model qwen3.8-flash-next --label vllm
  python3 scripts/llm_bench.py --url http://192.168.1.2:8080/v1 --model any --label llama \
      --names qwen3.8-flash-next,Qwen3.8-Flash-Next,gx10   # --names: проверка, какие имена модели принимает сервер
Части: --only speed,conc,prefill,tools,vision,names,quality  (по умолчанию все).
Результат — JSON в --out (по умолчанию bench_<label>.json) и таблица в stdout.

⚠ Мерить только на прогретом сервере: первый запуск после старта съедает JIT/графы.
⚠ Один запуск — не истина: скорость на этих машинах двугорбая, повторять ≥2 раза.
"""
import argparse
import base64
import json
import os
import statistics
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib

# ---------------------------------------------------------------- промпты

LLM_BENCH_PROMPTS = {
    "ru_prose": "Объясни простыми словами, чем отличается оптимистичная блокировка от пессимистичной в базах данных. "
                "Приведи по примеру на каждый случай и скажи, когда что выбирать.",
    "ru_code": "Напиши на Python потокобезопасный LRU-кэш с TTL на основе OrderedDict и threading.Lock. "
               "Только код с короткими комментариями на русском.",
    "json": "Верни СТРОГО JSON без пояснений: список из 5 задач разработчика, у каждой поля "
            "id (число), title (строка), priority (low|medium|high), estimate_hours (число), tags (массив строк).",
    "translate": "Переведи на английский, сохрани тон: «Мы не стали переписывать модуль с нуля — "
                 "вместо этого вынесли общую часть в библиотеку, а старые вызовы оставили тонкой обёрткой, "
                 "чтобы выкладка прошла без простоя.»",
    "reasoning": "У фермера есть лиса, гусь и мешок зерна, лодка берёт его и один предмет. Лису нельзя оставлять "
                 "с гусем, гуся с зерном. Опиши кратчайшую последовательность переправ, нумерованным списком.",
    "sql": "Есть таблицы orders(id, user_id, total, created_at) и users(id, name). Напиши запрос MySQL: "
           "топ-5 пользователей по сумме заказов за последние 30 дней и их долю от общей суммы в процентах.",
}

LLM_BENCH_TOOLS = [{
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Погода в городе на сегодня.",
        "parameters": {"type": "object", "properties": {
            "city": {"type": "string", "description": "Название города"},
            "unit": {"type": "string", "enum": ["c", "f"]}}, "required": ["city"]},
    },
}, {
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": "Выполнить SELECT к базе и вернуть строки.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]},
    },
}]

LLM_BENCH_TOOL_CASES = [
    ("Какая сейчас погода в Киеве? Ответь, вызвав инструмент.", "get_weather", {"city": "Киев"}),
    ("What's the weather in Paris in fahrenheit?", "get_weather", {"city": "Paris"}),
    ("Покажи 3 последних пользователя из таблицы users, сортировка по id по убыванию.", "run_sql", {"query": "users"}),
    ("Сколько заказов в таблице orders? Используй инструмент.", "run_sql", {"query": "orders"}),
    ("Погода в Львове в цельсиях.", "get_weather", {"city": "Льв"}),
]


# ---------------------------------------------------------------- http

def llm_bench_post(url, key, body, timeout=900, stream=False):
    req = urllib.request.Request(
        url.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    return urllib.request.urlopen(req, timeout=timeout)


def llm_bench_stream(args, messages, max_tokens, extra=None, model=None):
    """Один потоковый запрос. Возвращает {ttft, total, out_tokens, prompt_tokens, cached, text, error}."""
    body = {"model": model or args.model, "messages": messages, "max_tokens": max_tokens, "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": args.temp, "top_p": 0.95}
    if not args.think:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if extra:
        body.update(extra)
    res = {"ttft": None, "total": None, "out_tokens": 0, "prompt_tokens": 0, "cached": 0, "text": "", "error": None}
    t0 = time.perf_counter()
    chunks = 0
    try:
        with llm_bench_post(args.url, args.key, body) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                d = json.loads(payload)
                if d.get("usage"):
                    u = d["usage"]
                    res["out_tokens"] = u.get("completion_tokens", 0)
                    res["prompt_tokens"] = u.get("prompt_tokens", 0)
                    res["cached"] = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
                for ch in d.get("choices", []):
                    delta = ch.get("delta") or {}
                    piece = (delta.get("content") or "") + (delta.get("reasoning_content") or "") \
                        + (delta.get("reasoning") or "")
                    if piece or delta.get("tool_calls"):
                        if res["ttft"] is None:
                            res["ttft"] = time.perf_counter() - t0
                        chunks += 1
                        res["text"] += piece
    except Exception as e:  # noqa: BLE001 — замер не должен падать на одном запросе
        res["error"] = f"{type(e).__name__}: {e}"[:200]
    res["total"] = time.perf_counter() - t0
    if not res["out_tokens"]:
        res["out_tokens"] = chunks
    return res


def llm_bench_decode_rate(r):
    """ток/с генерации: токены после первого, за время после первого токена."""
    if r["error"] or r["ttft"] is None or r["out_tokens"] < 2:
        return None
    dt = r["total"] - r["ttft"]
    return (r["out_tokens"] - 1) / dt if dt > 0 else None


# ---------------------------------------------------------------- части замера

def llm_bench_speed(args):
    out = {}
    for name, prompt in LLM_BENCH_PROMPTS.items():
        rates, ttfts = [], []
        for _ in range(args.runs):
            r = llm_bench_stream(args, [{"role": "user", "content": prompt}], args.max_tokens)
            rate = llm_bench_decode_rate(r)
            if rate:
                rates.append(rate)
            if r["ttft"]:
                ttfts.append(r["ttft"])
        out[name] = {"tok_s": round(statistics.median(rates), 1) if rates else None,
                     "min": round(min(rates), 1) if rates else None,
                     "max": round(max(rates), 1) if rates else None,
                     "ttft_s": round(statistics.median(ttfts), 2) if ttfts else None}
    vals = [v["tok_s"] for v in out.values() if v["tok_s"]]
    out["_median_tok_s"] = round(statistics.median(vals), 1) if vals else None
    return out


def llm_bench_conc(args):
    out = {}
    prompts = list(LLM_BENCH_PROMPTS.values())
    for n in args.conc:
        results = [None] * n

        def work(i):
            results[i] = llm_bench_stream(args, [{"role": "user", "content": prompts[i % len(prompts)]
                                                  + f" (вариант {i})"}], args.max_tokens)

        t0 = time.perf_counter()
        ths = [threading.Thread(target=work, args=(i,)) for i in range(n)]
        [t.start() for t in ths]
        [t.join() for t in ths]
        wall = time.perf_counter() - t0
        ok = [r for r in results if r and not r["error"]]
        toks = sum(r["out_tokens"] for r in ok)
        ttfts = sorted(r["ttft"] for r in ok if r["ttft"])
        out[str(n)] = {"agg_tok_s": round(toks / wall, 1) if wall else None,
                       "per_stream_tok_s": round(statistics.median([x for x in map(llm_bench_decode_rate, ok) if x]), 1)
                       if ok and any(map(llm_bench_decode_rate, ok)) else None,
                       "ttft_p50": round(ttfts[len(ttfts) // 2], 2) if ttfts else None,
                       "ttft_max": round(ttfts[-1], 2) if ttfts else None,
                       "failed": n - len(ok)}
    return out


def llm_bench_filler(approx_tokens, salt):
    """Текст ~approx_tokens токенов, уникальный по salt (чтобы не попасть в префикс-кэш)."""
    base = ("Раздел {i}. Служба обработки заявок получает событие, проверяет права пользователя по каталогу, "
            "кладёт задание в очередь {q} и отвечает кодом 202. Воркер забирает задание, пишет трассу выполнения "
            "и сообщает о сбое через журнал. Идентификатор запуска: {salt}-{i}. ")
    parts, i = [], 0
    while len(parts) * 55 < approx_tokens:  # ~55 токенов на абзац в русском
        parts.append(base.format(i=i, q=i % 7, salt=salt))
        i += 1
    return "".join(parts)


def llm_bench_prefill(args):
    out = {}
    for size in args.prefill:
        salt = f"{os.getpid()}-{time.time_ns()}"
        text = llm_bench_filler(size, salt)
        msg = [{"role": "user", "content": text + "\n\nОтветь одним словом: «готово»."}]
        cold = llm_bench_stream(args, msg, 8)
        warm = llm_bench_stream(args, msg, 8)
        pt = cold["prompt_tokens"] or size
        out[str(size)] = {
            "prompt_tokens": pt,
            "cold_ttft_s": round(cold["ttft"], 2) if cold["ttft"] else None,
            "cold_tok_s": round(pt / cold["ttft"], 0) if cold["ttft"] else None,
            "cached_ttft_s": round(warm["ttft"], 2) if warm["ttft"] else None,
            "cached_tokens": warm["cached"],
            "error": cold["error"] or warm["error"]}
    return out


def llm_bench_tools(args):
    passed, rows = 0, []
    for prompt, want_name, want_args in LLM_BENCH_TOOL_CASES:
        body = {"model": args.model, "messages": [{"role": "user", "content": prompt}],
                "tools": LLM_BENCH_TOOLS, "tool_choice": "auto", "max_tokens": 400, "temperature": args.temp}
        if not args.think:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        row = {"prompt": prompt[:60], "ok": False}
        try:
            with llm_bench_post(args.url, args.key, body) as r:
                d = json.load(r)
            ch = d["choices"][0]
            calls = ch["message"].get("tool_calls") or []
            row["finish"] = ch.get("finish_reason")
            if calls:
                fn = calls[0]["function"]
                a = json.loads(fn["arguments"])
                row["called"] = fn["name"]
                row["args"] = a
                hint_ok = all(str(v).lower() in json.dumps(a, ensure_ascii=False).lower() for v in want_args.values())
                row["ok"] = fn["name"] == want_name and hint_ok
        except Exception as e:  # noqa: BLE001
            row["error"] = f"{type(e).__name__}: {e}"[:160]
        passed += row["ok"]
        rows.append(row)
    return {"passed": f"{passed}/{len(rows)}", "rows": rows}


def llm_bench_png(width, height, pixel):
    """PNG без зависимостей. pixel(x, y) -> (r, g, b)."""
    raw = b"".join(b"\x00" + b"".join(bytes(pixel(x, y)) for x in range(width)) for y in range(height))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def llm_bench_vision(args):
    """Четыре квадранта известных цветов: красный/синий сверху, зелёный/жёлтый снизу."""
    colors = {(0, 0): (220, 20, 20), (1, 0): (20, 20, 220), (0, 1): (20, 180, 20), (1, 1): (240, 220, 20)}
    png = llm_bench_png(256, 256, lambda x, y: colors[(x // 128, y // 128)])
    uri = "data:image/png;base64," + base64.b64encode(png).decode()
    q = ("Картинка разделена на четыре квадранта. Назови цвет каждого: верхний левый, верхний правый, "
         "нижний левый, нижний правый. Ответ одной строкой через запятую.")
    msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": uri}}, {"type": "text", "text": q}]}]
    r = llm_bench_stream(args, msgs, 80)
    low = r["text"].lower()
    hits = len({w for w in ("красн|red", "син|blue", "зелен|зелён|green", "жёлт|желт|yellow")
                if any(p in low for p in w.split("|"))})
    res = {"answer": r["text"].strip()[:200], "colors_found": f"{hits}/4", "ttft_s": round(r["ttft"], 2) if r["ttft"] else None,
           "error": r["error"]}
    if args.image:
        data = base64.b64encode(open(args.image, "rb").read()).decode()
        mime = "image/jpeg" if args.image.lower().endswith((".jpg", ".jpeg")) else "image/png"
        m2 = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}},
                                           {"type": "text", "text": args.image_question}]}]
        r2 = llm_bench_stream(args, m2, 300)
        res["user_image"] = {"answer": r2["text"].strip()[:600], "ttft_s": round(r2["ttft"], 2) if r2["ttft"] else None,
                             "error": r2["error"]}
    return res


def llm_bench_names(args):
    """Какие имена модели сервер принимает. Заведомо неверное обязано дать 404, иначе проверка ничего не значит."""
    out = {}
    for name in args.names + ["bogus-model-xyz"]:
        body = {"model": name, "messages": [{"role": "user", "content": "ok"}], "max_tokens": 4}
        try:
            with llm_bench_post(args.url, args.key, body, timeout=120) as r:
                out[name] = r.status
        except urllib.error.HTTPError as e:
            out[name] = e.code
        except Exception as e:  # noqa: BLE001
            out[name] = f"{type(e).__name__}"
    out["_control_ok"] = out.get("bogus-model-xyz") == 404
    return out


def llm_bench_quality(args):
    """Ответы целиком — для сравнения глазами и diff между серверами (при temperature 0)."""
    out = {}
    for name, prompt in LLM_BENCH_PROMPTS.items():
        r = llm_bench_stream(args, [{"role": "user", "content": prompt}], args.max_tokens,
                             extra={"temperature": 0, "top_p": 1.0})
        out[name] = {"text": r["text"], "tokens": r["out_tokens"], "error": r["error"]}
    return out


# ---------------------------------------------------------------- вывод

def llm_bench_print(res):
    print(f"\n=== {res['label']}  {res['url']}  model={res['model']}  think={res['think']}  temp={res['temp']} ===")
    if "speed" in res:
        print("\nОдин поток (ток/с генерации, медиана; TTFT):")
        for k, v in res["speed"].items():
            if not k.startswith("_"):
                print(f"  {k:10} {v['tok_s']!s:>7}   [{v['min']}–{v['max']}]   ttft {v['ttft_s']} с")
        print(f"  {'медиана':10} {res['speed']['_median_tok_s']!s:>7}")
    if "conc" in res:
        print("\nПараллельность:")
        for n, v in res["conc"].items():
            print(f"  C={n:>2}  суммарно {v['agg_tok_s']!s:>7} ток/с   на поток {v['per_stream_tok_s']!s:>6}   "
                  f"ttft p50 {v['ttft_p50']} / max {v['ttft_max']} с   ошибок {v['failed']}")
    if "prefill" in res:
        print("\nPrefill:")
        for n, v in res["prefill"].items():
            print(f"  ~{n:>6}: {v['prompt_tokens']} ток  холодный {v['cold_ttft_s']} с ({v['cold_tok_s']} ток/с)  "
                  f"повтор {v['cached_ttft_s']} с (кэш {v['cached_tokens']})  {v['error'] or ''}")
    if "tools" in res:
        print(f"\nTool calls: {res['tools']['passed']}")
        for r in res["tools"]["rows"]:
            print(f"  {'✓' if r['ok'] else '✗'} {r['prompt']:60} -> {r.get('called')} {r.get('args', '')} {r.get('error', '')}")
    if "vision" in res:
        v = res["vision"]
        print(f"\nЗрение: цветов {v['colors_found']}  ответ: {v['answer']!r}  {v['error'] or ''}")
        if "user_image" in v:
            print(f"  ваша картинка: {v['user_image']['answer']!r}")
    if "names" in res:
        print(f"\nИмена модели: {res['names']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="база API с /v1")
    ap.add_argument("--model", required=True)
    ap.add_argument("--label", default="run")
    ap.add_argument("--key", default=os.environ.get("GX10_API_KEY", ""))
    ap.add_argument("--only", default="speed,conc,prefill,tools,vision,names")
    ap.add_argument("--runs", type=int, default=3, help="повторов на промпт в speed")
    ap.add_argument("--max-tokens", type=int, default=384)
    ap.add_argument("--temp", type=float, default=0.7)
    ap.add_argument("--think", action="store_true", help="включить размышления (по умолчанию выключены)")
    ap.add_argument("--conc", type=lambda s: [int(x) for x in s.split(",")], default=[1, 2, 4, 8])
    ap.add_argument("--prefill", type=lambda s: [int(x) for x in s.split(",")], default=[2000, 8000, 32000])
    ap.add_argument("--names", type=lambda s: s.split(","), default=[], help="имена модели для проверки через запятую")
    ap.add_argument("--image", help="своя картинка (скриншот) для проверки зрения")
    ap.add_argument("--image-question", default="Перепиши весь видимый текст на картинке.")
    ap.add_argument("--out")
    args = ap.parse_args()
    if not args.key:
        sys.exit("нужен ключ: GX10_API_KEY или --key")
    if not args.names:
        args.names = [args.model]
    parts = {"speed": llm_bench_speed, "conc": llm_bench_conc, "prefill": llm_bench_prefill, "tools": llm_bench_tools,
             "vision": llm_bench_vision, "names": llm_bench_names, "quality": llm_bench_quality}
    res = {"label": args.label, "url": args.url, "model": args.model, "think": args.think, "temp": args.temp,
           "when": time.strftime("%Y-%m-%d %H:%M:%S")}
    for name in args.only.split(","):
        print(f"… {name}", file=sys.stderr, flush=True)
        res[name] = parts[name](args)
    path = args.out or f"bench_{args.label}.json"
    with open(path, "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    llm_bench_print(res)
    print(f"\nJSON: {path}")


if __name__ == "__main__":
    main()
