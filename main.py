"""Утренняя сводка: CSV -> метрики и правила -> Gemini -> проверка -> Telegram."""
import argparse
import csv
import html
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).parent

# Пороги правил. Меняются под конкретный магазин.
MAX_DRR = 20.0        # % рекламы в выручке
MIN_DAYS_STOCK = 7    # дней продаж на остатке
MAX_DROP = 35.0       # % падения заказов к вчера
RED = {"oos_with_ads", "ads_no_orders", "high_drr"}

# Три разных вида денег. Между собой не складываются.
MONEY = {
    "overspend": "перерасход рекламы за день",
    "at_risk": "выручка под риском в день",
    "drop": "падение выручки к вчера",
}

SKU_RE = re.compile(r"\b[A-Z]{2,}-\d{2,}\b")


def read_csv(name):
    with open(ROOT / "data" / name, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def analyze_sku(days, price):
    """days: строки продаж одного SKU по возрастанию даты. price: строка каталога или None."""
    last = days[-1]
    orders, revenue = int(last["orders"]), float(last["revenue"])
    ads, stock = float(last["ad_spend"]), int(last["stock"])
    prev = int(days[-2]["orders"]) if len(days) > 1 else 0
    tempo = sum(int(d["orders"]) for d in days) / len(days)

    drr = round(ads / revenue * 100, 1) if revenue else None
    days_left = round(stock / tempo, 1) if tempo else None
    change = round((orders - prev) / prev * 100, 1) if prev else None

    signals, actions, extra = [], [], {}
    low_stock = days_left is not None and days_left < MIN_DAYS_STOCK

    if ads > 0 and orders == 0:
        signals.append("ads_no_orders")
        actions.append("Остановить рекламу и проверить карточку товара")
    elif drr is not None and drr > MAX_DRR:
        signals.append("high_drr")
        actions.append("Снизить ставки и отключить дорогие запросы")

    if low_stock and ads > 0:
        signals.append("oos_with_ads")
        actions.append("Остановить рекламу и заказать поставку")
    elif low_stock:
        signals.append("low_stock")
        actions.append("Заказать поставку")

    # при нуле заказов это уже "реклама без заказов", второй сигнал не нужен
    if change is not None and -change > MAX_DROP and orders > 0 and not low_stock:
        signals.append("orders_drop")
        actions.append("Проверить цену, отзывы, фото и место в поиске")

    if price:
        our, low = int(price["our_price"]), int(price["min_price"])
        rival = int(price["competitor_price"]) if price["competitor_price"] else None
        if rival is not None and rival < our:
            extra = {"our_price": our, "competitor_price": rival, "min_price": low}
            if rival < low:
                signals.append("price_stop_loss")
                actions.append(f"Цену не снижать: минимум {low} ₽")
                extra["manager_note"] = price["manager_note"].strip()
            else:
                signals.append("price_can_lower")
                actions.append(f"Можно снизить цену до {rival} ₽, минимум {low} ₽")

    money = []

    def add_money(kind, rub):
        if rub > 0:
            money.append({"type": kind, "label": MONEY[kind], "rub": round(rub)})

    if "ads_no_orders" in signals:
        add_money("overspend", ads)  # весь расход без отдачи
    if "high_drr" in signals:
        add_money("overspend", ads - revenue * MAX_DRR / 100)  # всё, что выше порога
    if "oos_with_ads" in signals or "low_stock" in signals:
        sold = sum(int(d["orders"]) for d in days)
        if sold:  # средний темп * средняя цена продажи
            add_money("at_risk", tempo * sum(float(d["revenue"]) for d in days) / sold)
    if "orders_drop" in signals:
        add_money("drop", float(days[-2]["revenue"]) - revenue)

    return {
        "sku": last["sku"], "name": last["name"],
        "priority": "red" if RED & set(signals) else "yellow",
        "signals": signals, "action": ". ".join(actions), "money": money,
        "orders": orders, "orders_prev_day": prev, "orders_change_pct": change,
        "revenue": round(revenue), "ad_spend": round(ads), "drr_pct": drr,
        "stock": stock, "avg_daily_orders": round(tempo, 1), "days_of_stock": days_left,
        **extra,
    }


def build_report():
    sales = sorted(read_csv("sales.csv"), key=lambda r: r["date"])
    catalog = {r["sku"]: r for r in read_csv("catalog.csv")}
    if not sales:
        sys.exit("data/sales.csv пуст")

    last_date = sales[-1]["date"]
    by_sku = {}
    for row in sales:
        by_sku.setdefault(row["sku"], []).append(row)

    problems, revenue, ads, stale = [], 0.0, 0.0, []
    for sku, days in by_sku.items():
        if days[-1]["date"] != last_date:
            stale.append(sku)  # нет строки за последний день
            continue
        revenue += float(days[-1]["revenue"])
        ads += float(days[-1]["ad_spend"])
        item = analyze_sku(days, catalog.get(sku))
        if item["signals"]:
            problems.append(item)

    # Срочные по убыванию самой крупной суммы (не суммы сумм), остальные по SKU
    def order(p):
        red = p["priority"] == "red"
        top = max((x["rub"] for x in p["money"]), default=0)
        return (not red, -top if red else 0, p["sku"])

    problems.sort(key=order)
    total = len(by_sku) - len(stale)
    report = {
        "date": ".".join(reversed(last_date.split("-"))),
        "problems": problems,
        "totals": {
            "revenue": round(revenue),
            "drr_pct": round(ads / revenue * 100, 1) if revenue else None,
            "healthy": total - len(problems),
            "total_sku": total,
        },
    }
    if stale:
        print(f"Нет данных за {last_date}: {', '.join(stale)}", file=sys.stderr)
    return report


def describe(p):
    """Текст проблем для резервной сводки."""
    texts = {
        "ads_no_orders": f"реклама {p['ad_spend']} ₽, заказов 0",
        "high_drr": f"ДРР {p['drr_pct']}%",
        "oos_with_ads": f"остаток {p['stock']} шт, это {p['days_of_stock']} дн., реклама идёт",
        "low_stock": f"остаток {p['stock']} шт, это {p['days_of_stock']} дн.",
        "orders_drop": f"заказы {p['orders_prev_day']} → {p['orders']} ({p['orders_change_pct']}%)",
        "price_can_lower": f"конкурент {p.get('competitor_price')} ₽, у нас {p.get('our_price')} ₽",
        "price_stop_loss": f"конкурент {p.get('competitor_price')} ₽, ниже нашего минимума",
    }
    return "; ".join(texts[s] for s in p["signals"])


def fallback_text(report):
    lines = [f"<b>Сводка за {report['date']}</b>", "<i>(AI недоступен, базовая сводка)</i>"]
    for key, title in (("red", "🔴 <b>Срочно (горит сейчас)</b>"),
                       ("yellow", "🟡 <b>Проверить сегодня</b>")):
        items = [p for p in report["problems"] if p["priority"] == key]
        if not items:
            continue
        lines += ["", title]
        for p in items:
            line = f"<b>{html.escape(p['sku'])}</b> {html.escape(p['name'])}: {describe(p)}. {html.escape(p['action'])}."
            for x in p["money"]:
                line += f" <b>{x['label'].capitalize()}: {x['rub']} ₽.</b>"
            if p.get("manager_note"):
                line += f" <i>{html.escape(p['manager_note'])}</i>"
            lines.append(line)
    t = report["totals"]
    drr = "нет выручки" if t["drr_pct"] is None else f"{t['drr_pct']}%"
    lines += ["", "🟢 <b>Итоги дня</b>",
              f"Выручка {t['revenue']} ₽, средний ДРР {drr}, в норме {t['healthy']} из {t['total_sku']} товаров."]
    return "\n".join(lines)


def numbers(text):
    """Числа из текста. '31 500', '31500' и '26,0' приводятся к одному виду, знак не учитывается."""
    text = SKU_RE.sub(" ", text)
    text = re.sub(r"(?<=\d)[ \u00a0\u202f](?=\d{3}(?!\d))", "", text)
    return {float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", text)}


def sanity_check(text, report):
    """Возвращает список претензий к ответу LLM. Пустой список: ответ можно отправлять."""
    if not text.strip():
        return ["пустой ответ"]
    errors = []
    expected = {p["sku"] for p in report["problems"]}
    found = set(SKU_RE.findall(text))
    if expected - found:
        errors.append(f"пропущены SKU: {sorted(expected - found)}")
    if found - expected:
        errors.append(f"лишние SKU: {sorted(found - expected)}")

    unknown = numbers(text) - numbers(json.dumps(report, ensure_ascii=False))
    if unknown:
        errors.append(f"числа не из расчётов: {sorted(unknown)}")

    if "🟡" in text:
        after_yellow = text.split("🟡", 1)[1]
        moved = [p["sku"] for p in report["problems"] if p["priority"] == "red" and p["sku"] in after_yellow]
        if moved:
            errors.append(f"срочные не в том блоке: {moved}")

    # у каждого товара его сумма с правильным названием
    for p in report["problems"]:
        start = text.find(p["sku"])
        if start < 0:
            continue
        block = re.split(r"🟡|🟢", text[start + len(p["sku"]):])[0]
        next_sku = SKU_RE.search(block)
        block = block[:next_sku.start()] if next_sku else block
        for x in p["money"]:
            if x["label"] not in block.lower() or x["rub"] not in numbers(block):
                errors.append(f"{p['sku']}: нет суммы «{x['label']}: {x['rub']}»")

    found_red = [s for s in dict.fromkeys(SKU_RE.findall(text))
                 if s in {p["sku"] for p in report["problems"] if p["priority"] == "red"}]
    if found_red != [p["sku"] for p in report["problems"] if p["priority"] == "red" and p["sku"] in found_red]:
        errors.append("срочные не в порядке сумм")

    stripped = re.sub(r"<(b|i)>(.*?)</\1>", r"\2", text, flags=re.S)
    stripped = re.sub(r"<(b|i)>(.*?)</\1>", r"\2", stripped, flags=re.S)  # вложенные теги
    if "<" in stripped or "**" in text or re.search(r"&(?!amp;|lt;|gt;|quot;)", text):
        errors.append("разметка, которую Telegram не примет")
    return errors


def ask_gemini(report):
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                          http_options=types.HttpOptions(timeout=30_000))
    response = client.models.generate_content(
        model=os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite",
        contents=json.dumps(report, ensure_ascii=False),
        config=types.GenerateContentConfig(
            system_instruction=(ROOT / "prompts" / "summary.txt").read_text(encoding="utf-8")),
    )
    usage = response.usage_metadata
    tokens = usage.total_token_count if usage else None
    return (response.text or "").strip(), tokens


def make_summary(report):
    meta = {"status": "fallback", "reason": None, "tokens": None, "seconds": None}
    if not os.getenv("GEMINI_API_KEY"):
        meta["reason"] = "нет GEMINI_API_KEY"
        return fallback_text(report), meta
    start = time.monotonic()
    try:
        text, meta["tokens"] = ask_gemini(report)
        errors = sanity_check(text, report)
        if not errors:
            meta["status"] = "ai"
        else:
            meta["reason"] = "; ".join(errors)
            meta["rejected_text"] = text
    except Exception as e:  # любая ошибка API не должна отменять утреннюю сводку
        meta["reason"] = f"{type(e).__name__}: {e}"[:300]
    meta["seconds"] = round(time.monotonic() - start, 1)
    return (text if meta["status"] == "ai" else fallback_text(report)), meta


def send_telegram(text):
    """Возвращает None при успехе или текст ошибки. Токен в ошибку не попадает."""
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return "в .env нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID"
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"}, timeout=20)
    except requests.RequestException as e:
        return f"нет связи с Telegram ({type(e).__name__})"
    return None if r.ok else f"Telegram ответил {r.status_code}: {r.text[:200]}"


def main():
    parser = argparse.ArgumentParser(description="Утренняя сводка по магазину")
    parser.add_argument("--dry-run", action="store_true", help="не отправлять в Telegram")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # эмодзи в консоли Windows
    load_dotenv(ROOT / ".env")

    report = build_report()
    text, meta = make_summary(report)

    day = "-".join(reversed(report["date"].split(".")))
    out = ROOT / "output" / f"{day}.json"
    out.parent.mkdir(exist_ok=True)
    result = {"ai": meta, "report": report, "text": text, "sent": False}

    def save():
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    save()
    print(text)
    print(f"\n[{meta['status']}] {meta['reason'] or ''} токены: {meta['tokens']}, секунды: {meta['seconds']}")
    print(f"Сохранено: {out}")

    if args.dry_run:
        return
    error = send_telegram(text)
    if error:
        sys.exit(f"Не отправлено: {error}")
    result["sent"] = True
    save()
    print("Отправлено в Telegram")


if __name__ == "__main__":
    main()
