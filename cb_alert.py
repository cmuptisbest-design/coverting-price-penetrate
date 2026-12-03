"""可轉債標的股「突破轉換價」每日通知。

流程：讀 cb_data.csv（轉換價表）→ 取標的股收盤價 → 依「股價 ÷ 轉換價」分區 → 傳 Telegram。

股價來源（依序）：
  1. 證交所 STOCK_DAY_ALL（上市，一次抓全部）
  2. 櫃買中心 tpex_mainboard_quotes（上櫃，一次抓全部）
  3. 上面兩個都沒有的代號，才用 yfinance 逐檔補（.TW → .TWO 都會試）

「今日新突破」＝今天在轉換價之上、但上一個資料日不在的券。
上一個資料日的名單存在 state/breakouts.json，由 workflow 提交回 repo。
同一資料日已發送過（週末、休市日）就不再重送；手動執行時設 FORCE_SEND=1 可強制重送。
"""
import html
import json
import os
import time
from datetime import datetime

import pandas as pd
import requests

# ================= 設定區 =================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
CSV_FILE_PATH = "cb_data.csv"
STATE_PATH = os.path.join("state", "breakouts.json")
NEAR_LO = 95.0          # 接近轉換價：股價 ÷ 轉換價 ×100 ≥ 95 且 < 100
CALL_ZONE = 130.0       # ≥130：強制贖回條件常見門檻（連續 30 營業日 ≥ 轉換價 130%）
MSG_LIMIT = 3800        # Telegram 單則上限 4096，留緩衝
UA = {"User-Agent": "Mozilla/5.0"}
# ==========================================


def log(msg, level="INFO"):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{level}] {msg}")


def send_telegram_message(msg):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        log("Telegram 環境變數未設定，跳過發送", "WARNING")
        print(msg)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": msg, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    try:
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code == 200:
            log(f"Telegram 發送成功（{len(msg)} 字）")
            return True
        log(f"Telegram 發送失敗: {r.status_code} - {r.text[:200]}", "ERROR")
    except Exception as e:
        log(f"Telegram 發生錯誤: {e}", "ERROR")
    return False


def _num(s):
    try:
        v = float(str(s).replace(",", "").strip())
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _roc_to_iso(s):
    """'1151203' → '2026-12-03'；其他格式原樣回傳。"""
    s = str(s or "").strip()
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911}-{s[3:5]}-{s[5:]}"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def fetch_exchange_prices():
    """回傳 ({代號: 收盤價}, {來源: 資料日})。任一來源失敗只記 log，不中斷。"""
    prices, dates = {}, {}
    try:
        d = requests.get("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                         headers=UA, timeout=60).json()
        for r in d:
            p = _num(r.get("ClosingPrice"))
            if p:
                prices[str(r.get("Code", "")).strip()] = p
        if d:
            dates["上市"] = _roc_to_iso(d[0].get("Date", ""))
        log(f"證交所收盤價 {len(d)} 筆")
    except Exception as e:
        log(f"證交所收盤價取得失敗: {e}", "WARNING")
    try:
        d = requests.get("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
                         headers=UA, timeout=60).json()
        for r in d:
            p = _num(r.get("Close"))
            if p:
                prices[str(r.get("SecuritiesCompanyCode", "")).strip()] = p
        if d:
            dates["上櫃"] = _roc_to_iso(d[0].get("Date", ""))
        log(f"櫃買中心收盤價 {len(d)} 筆")
    except Exception as e:
        log(f"櫃買中心收盤價取得失敗: {e}", "WARNING")
    return prices, dates


def yf_price(code):
    """yfinance 補價：.TW 與 .TWO 各試一次，任何一邊拋例外都繼續試另一邊。"""
    try:
        import yfinance as yf
    except ImportError:
        return None
    for suffix in (".TW", ".TWO"):
        try:
            p = yf.Ticker(code + suffix).fast_info.get("lastPrice")
            if p is not None and pd.notna(p) and p > 0:
                return float(p)
        except Exception:
            continue
    return None


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def fmt_price(p):
    return f"{p:,.2f}".rstrip("0").rstrip(".") if p < 1000 else f"{p:,.0f}"


def line(r, new_codes):
    tag = "🆕" if r["bond_code"] in new_codes else "•"
    return (f"{tag} {html.escape(r['bond'])} {r['stock']}｜"
            f"{fmt_price(r['price'])} / {fmt_price(r['conv'])}｜<b>{r['ratio'] - 100:+.1f}%</b>")


def section(title, rows, new_codes, collapse):
    if not rows:
        return []
    body = "\n".join(line(r, new_codes) for r in rows)
    if collapse:
        body = f"<blockquote expandable>{body}</blockquote>"
    return [f"<b>{title}（{len(rows)}）</b>", body, ""]


def split_messages(blocks):
    """依區塊切成多則，每則 ≤ MSG_LIMIT；單一區塊過長時依行切。"""
    msgs, cur = [], ""
    for b in blocks:
        piece = b + "\n"
        if len(cur) + len(piece) <= MSG_LIMIT:
            cur += piece
            continue
        if cur:
            msgs.append(cur)
            cur = ""
        if len(piece) <= MSG_LIMIT:
            cur = piece
            continue
        # 過長的展開區塊：拿掉 blockquote 標籤後逐行切，各段再包回去
        quoted = b.startswith("<blockquote")
        inner = b.replace("<blockquote expandable>", "").replace("</blockquote>", "")
        chunk = ""
        for ln in inner.split("\n"):
            if len(chunk) + len(ln) + 60 > MSG_LIMIT:
                msgs.append(f"<blockquote expandable>{chunk}</blockquote>\n" if quoted else chunk)
                chunk = ""
            chunk += ("\n" if chunk else "") + ln
        cur = (f"<blockquote expandable>{chunk}</blockquote>\n" if quoted else chunk + "\n")
    if cur.strip():
        msgs.append(cur)
    return msgs


def main():
    log("可轉債突破轉換價監控啟動")
    try:
        df = pd.read_csv(CSV_FILE_PATH, dtype=str)
    except Exception as e:
        send_telegram_message(f"⚠️ 突破轉換價通知：讀取 {CSV_FILE_PATH} 失敗（{html.escape(str(e))}）")
        return
    need = ["標的債券", "轉換標的代碼", "轉換價格"]
    if any(c not in df.columns for c in need) or df.empty:
        send_telegram_message("⚠️ 突破轉換價通知：cb_data.csv 欄位缺失或沒有資料，停止檢查。")
        return

    prices, dates = fetch_exchange_prices()

    rows, bad, failed = [], 0, []
    for _, r in df.iterrows():
        bond = str(r.get("標的債券", "")).strip() or "未知"
        stock = str(r.get("轉換標的代碼", "")).strip()
        conv = _num(r.get("轉換價格"))
        if not (stock.isdigit() and len(stock) == 4) or not conv:
            bad += 1
            continue
        price = prices.get(stock)
        if price is None:
            price = yf_price(stock)
            time.sleep(0.2)
        if price is None:
            failed.append(f"{bond} {stock}")
            continue
        rows.append({"bond": bond, "bond_code": str(r.get("債券代號", bond)).strip(),
                     "stock": stock, "conv": conv, "price": price,
                     "ratio": price / conv * 100.0})

    above = sorted((x for x in rows if x["ratio"] >= 100), key=lambda x: -x["ratio"])
    near = sorted((x for x in rows if NEAR_LO <= x["ratio"] < 100), key=lambda x: -x["ratio"])
    below_n = sum(1 for x in rows if x["ratio"] < NEAR_LO)

    data_date = max(dates.values()) if dates else datetime.now().strftime("%Y-%m-%d")
    today_codes = sorted(x["bond_code"] for x in above)
    state = load_state() or {}
    if state.get("date") == data_date and state.get("sent") and not os.environ.get("FORCE_SEND"):
        log(f"資料日 {data_date} 已發送過（週末／休市日），不重複發送")
        return
    if state.get("date") == data_date:                    # 同日重跑：沿用當天的比對基準
        prev_date, prev_codes = state.get("prev_date"), set(state.get("prev_codes", []))
    else:                                                 # 新的資料日：昨天的名單變成比對基準
        prev_date, prev_codes = state.get("date"), set(state.get("codes", []))
    base_known = prev_date is not None
    new_codes = set(today_codes) - prev_codes if base_known else set()
    new_state = {"date": data_date, "codes": today_codes,
                 "prev_date": prev_date, "prev_codes": sorted(prev_codes)}

    gone = sorted(prev_codes - set(today_codes)) if base_known else []
    zone_call = [x for x in above if x["ratio"] >= CALL_ZONE]
    zone_mid = [x for x in above if 110 <= x["ratio"] < CALL_ZONE]
    zone_new = [x for x in above if x["ratio"] < 110]
    fresh = [x for x in above if x["bond_code"] in new_codes]

    head = [f"<b>🔔 轉換價突破日報｜{data_date[5:].replace('-', '/')} 收盤</b>",
            f"突破 <b>{len(above)}</b>（🆕 新突破 {len(fresh)}）｜接近 {len(near)}｜未達 {below_n}",
            "格式：債券 代號｜股價 / 轉換價｜超出幅度", ""]
    if not base_known:
        head.insert(2, "（第一次執行，沒有前一日名單可比對，明天起標示 🆕）")

    blocks = ["\n".join(head)]
    if fresh:
        blocks.append("\n".join(section("🆕 今日新突破", fresh, new_codes, False)))
    blocks.append("\n".join(section("✅ 100–110%　剛站上", zone_new, new_codes, len(zone_new) > 8)))
    blocks.append("\n".join(section("📈 110–130%", zone_mid, new_codes, True)))
    blocks.append("\n".join(section(f"⚠️ ≥{CALL_ZONE:.0f}%　強贖條件區", zone_call, new_codes, True)))
    blocks.append("\n".join(section("👀 接近轉換價 95–100%", near, new_codes, len(near) > 8)))

    foot = []
    if gone:
        names = {x["bond_code"]: x["bond"] for x in rows}
        foot.append(f"↘️ 跌回轉換價以下 {len(gone)} 檔：" +
                    "、".join(html.escape(names.get(c, c)) for c in gone[:15]) +
                    ("…" if len(gone) > 15 else ""))
    src = "、".join(f"{k} {v}" for k, v in dates.items()) or "yfinance"
    foot.append(f"資料：{src}｜轉換價表 {CSV_FILE_PATH}（{len(df)} 筆）")
    if failed or bad:
        foot.append(f"⚠️ 取價失敗 {len(failed)}｜代號或轉換價格式錯誤 {bad}"
                    + (f"：{html.escape('、'.join(failed[:10]))}" + ("…" if len(failed) > 10 else "")
                       if failed else ""))
    else:
        foot.append("✓ 全部取價成功")
    blocks.append("\n".join(foot))

    blocks = [b for b in blocks if b.strip()]
    msgs = split_messages(blocks)
    ok = True
    for i, m in enumerate(msgs, 1):
        if len(msgs) > 1:
            m = f"<i>（{i}/{len(msgs)}）</i>\n" + m
        ok = send_telegram_message(m.rstrip()) and ok
        time.sleep(1.5)
    new_state["sent"] = ok
    save_state(new_state)
    log(f"完成：突破 {len(above)}、新突破 {len(fresh)}、接近 {len(near)}、失敗 {len(failed)}、"
        f"格式錯誤 {bad}，共 {len(msgs)} 則")


if __name__ == "__main__":
    main()
