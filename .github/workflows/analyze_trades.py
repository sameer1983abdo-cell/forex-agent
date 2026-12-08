import json
import os
import urllib.request
from datetime import datetime, timezone

SIGNAL_FILE = "signal.json"
LAST_SIGNAL_FILE = "last_executed_signal.json"
BE_STATE_FILE = "be_protected_positions.json"
OUTPUT_REPORT_FILE = "AI_TRADE_INSIGHTS.txt"
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "openai/gpt-oss-20b"


def read_json_safe(path: str, fallback: dict) -> dict:
    if not os.path.exists(path):
        return dict(fallback)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else dict(fallback)
    except Exception:
        return dict(fallback)


def build_trade_snapshot() -> dict:
    signal_data = read_json_safe(SIGNAL_FILE, {})
    last_exec = read_json_safe(LAST_SIGNAL_FILE, {})
    be_state = read_json_safe(BE_STATE_FILE, {})

    assets_overview = []
    for item in signal_data.get("all_assets", []):
        if isinstance(item, dict):
            assets_overview.append(
                {
                    "asset": item.get("asset"),
                    "status": item.get("status"),
                    "action": item.get("action"),
                    "reason": item.get("reason"),
                    "sl_pips": item.get("sl_pips"),
                    "tp_pips": item.get("tp_pips"),
                    "half_tp_be": item.get("half_tp_be"),
                    "be_buffer_pips": item.get("be_buffer_pips"),
                }
            )

    recent_trades = last_exec.get("recent_trades", [])[-5:]

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "scanner_status": signal_data.get("status", "UNKNOWN"),
        "scanner_updated_at": signal_data.get("updated_at_utc", ""),
        "active_signals_count": len(signal_data.get("signals", []) or []),
        "assets": assets_overview,
        "recent_trades": recent_trades,
        "be_protected_positions": be_state.get("protected_ids", []),
    }


def ask_groq_for_analysis(snapshot: dict, api_key: str) -> str:
    prompt = f"""أنت محلل أنظمة تداول خوارزمي. راجع ملخص البيانات التالي لوكيل التداول الآلي وأجب باللغة العربية بأسلوب واضح ومباشر ومفهوم للمستخدم:

1. تشخيص الوضع الحالي: ما سبب عدم فتح صفقات جديدة حالياً وماذا يظهر من حالة الأصول وآخر الصفقات؟
2. تقييم الإعدادات والهدف (50% TP): هل قيم SL وTP وهامش التأمين (be_buffer_pips) منطقية لكل أصل؟
3. أبرز نقطة ضعف أو مخاطرة حالية: ما الذي يجب الانتباه له؟
4. خطوة عملية واحدة مقترحة للتجربة: اقتراح واضح ومحدد دون تعقيد.

بيانات النظام:
{json.dumps(snapshot, ensure_ascii=False, indent=2)}
"""

    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "forex-agent-analyzer",
    }

    req = urllib.request.Request(
        GROQ_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        return body["choices"][0]["message"]["content"].strip()


def main() -> None:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        print("تنبيه: متغير البيئة GROQ_API_KEY غير مضبوط. قم بتعيينه قبل التشغيل.")
        return

    snapshot = build_trade_snapshot()
    print("تم تجهيز ملخص البيانات بنجاح. جاري إرسال الملخص إلى Groq للتحليل...")
    analysis = ask_groq_for_analysis(snapshot, api_key)

    report_text = (
        f"تاريخ التقرير: {snapshot['generated_at_utc']}\n"
        f"========================================\n\n"
        f"{analysis}\n"
    )

    with open(OUTPUT_REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(report_text)

    print("\n--- نتيجة التحليل ---\n")
    print(analysis)
    print(f"\nتم حفظ التقرير في: {OUTPUT_REPORT_FILE}")


if __name__ == "__main__":
    main()
