import os
import pandas as pd
import requests
import yfinance as yf
import time
import html
from datetime import datetime

# ================= 設定區 =================
TELEGRAM_TOKEN = os.environ.get('TELEGRAM_TOKEN')
CHAT_ID = os.environ.get('CHAT_ID')
CSV_FILE_PATH = 'cb_data.csv'
MAX_RETRIES = 2  # 股價查詢重試次數
RETRY_DELAY = 1  # 重試延遲（秒）
# ==========================================


def log(msg, level="INFO"):
    """統一日誌輸出格式"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [{level}] {msg}")


def send_telegram_message(msg):
    """發送 Telegram 訊息"""
    if not TELEGRAM_TOKEN or not CHAT_ID:
        log("Telegram 環境變數未設定，跳過發送", "WARNING")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": msg,
        "parse_mode": "HTML"
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code == 200:
            log(f"Telegram 發送成功 (訊息長度: {len(msg)})", "INFO")
            return True
        else:
            log(f"Telegram 發送失敗: {response.status_code} - {response.text}", "ERROR")
            return False
    except Exception as e:
        log(f"Telegram 發生錯誤: {e}", "ERROR")
        return False


def get_stock_price(stock_code, retries=MAX_RETRIES):
    """
    取得台股即時/最新收盤價
    優先嘗試上市（TW），再嘗試上櫃（TWO）
    """
    for attempt in range(retries):
        try:
            # 優先嘗試上市
            stock = yf.Ticker(f"{stock_code}.TW")
            price = stock.fast_info.get('lastPrice')

            if price is not None and pd.notna(price) and price > 0:
                return price

            # 嘗試上櫃
            stock = yf.Ticker(f"{stock_code}.TWO")
            price = stock.fast_info.get('lastPrice')

            if price is not None and pd.notna(price) and price > 0:
                return price

            log(f"股票代碼 {stock_code} 查詢無報價", "WARNING")
            return None

        except Exception as e:
            if attempt < retries - 1:
                log(f"股票代碼 {stock_code} 查詢失敗 (第 {attempt + 1} 次)，{RETRY_DELAY} 秒後重試...", "WARNING")
                time.sleep(RETRY_DELAY)
            else:
                log(f"股票代碼 {stock_code} 查詢最終失敗: {type(e).__name__}: {e}", "ERROR")
                return None


def validate_csv_data(df):
    """驗證 CSV 資料格式"""
    required_cols = ['標的債券', '轉換標的代碼', '轉換價格']

    missing_cols = [col for col in required_cols if col not in df.columns]
    if missing_cols:
        log(f"CSV 欄位缺失: {', '.join(missing_cols)}", "ERROR")
        return False

    if df.empty:
        log("CSV 檔案為空", "WARNING")
        return False

    log(f"CSV 驗證成功，共 {len(df)} 筆資料", "INFO")
    return True


def main():
    log("=" * 50, "INFO")
    log("可轉債突破轉換價監控系統啟動", "INFO")
    log("=" * 50, "INFO")

    # ===== 讀取 CSV =====
    log(f"讀取 CSV 檔案: {CSV_FILE_PATH}", "INFO")
    try:
        df = pd.read_csv(CSV_FILE_PATH)
    except FileNotFoundError:
        log(f"找不到檔案: {CSV_FILE_PATH}", "ERROR")
        send_telegram_message(f"⚠️ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - CSV 檔案不存在：{CSV_FILE_PATH}")
        return
    except Exception as e:
        log(f"讀取 CSV 檔案出錯: {e}", "ERROR")
        send_telegram_message(f"⚠️ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - 讀取 CSV 檔案出錯：{e}")
        return

    # ===== 驗證 CSV 格式 =====
    if not validate_csv_data(df):
        send_telegram_message(f"⚠️ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - CSV 格式錯誤或資料為空，停止檢查。")
        return

    # ===== 初始化統計變數 =====
    alert_messages = []
    statistics = {
        'total': len(df),
        'invalid_code': 0,
        'invalid_price': 0,
        'price_fetch_fail': 0,
        'checked': 0,
        'breakthrough': 0,
        'no_breakthrough': 0
    }

    log("開始比對即時股價與轉換價...", "INFO")

    for index, row in df.iterrows():
        # 取得債券名稱
        raw_bond_name = str(row.get('標的債券', '未知標的')).strip()
        bond_name = html.escape(raw_bond_name)

        # 取得並驗證股票代碼
        stock_code = str(row['轉換標的代碼']).strip()
        if not stock_code.isdigit() or len(stock_code) != 4:
            log(f"[第 {index + 1} 筆] 股票代碼格式錯誤: '{stock_code}' ({raw_bond_name})", "WARNING")
            statistics['invalid_code'] += 1
            continue

        # 取得並驗證轉換價格
        try:
            conv_price = float(row['轉換價格'])
            if conv_price <= 0:
                raise ValueError("轉換價格必須大於 0")
        except (ValueError, TypeError) as e:
            log(f"[第 {index + 1} 筆] 轉換價格格式錯誤: '{row['轉換價格']}' ({raw_bond_name}) - {e}", "WARNING")
            statistics['invalid_price'] += 1
            continue

        # 取得股價
        current_price = get_stock_price(stock_code)
        if current_price is None:
            statistics['price_fetch_fail'] += 1
            continue

        # 更新已檢查筆數
        statistics['checked'] += 1

        # 比對邏輯
        if current_price > conv_price:
            premium_pct = ((current_price - conv_price) / conv_price) * 100

            msg = f"🔔 <b>{bond_name} ({stock_code})</b> 突破轉換價！\n" \
                  f"🎯 轉換價: <code>{conv_price}</code>\n" \
                  f"📈 目前市價: <code>{current_price:.2f}</code>\n" \
                  f"🔥 超出幅度: {premium_pct:.1f}%"

            alert_messages.append(msg)
            statistics['breakthrough'] += 1
            log(f"✅ [第 {index + 1} 筆] 發現突破: {raw_bond_name} ({stock_code}) - 股價 {current_price:.2f} > 轉換價 {conv_price}", "INFO")
        else:
            statistics['no_breakthrough'] += 1
            log(f"❌ [第 {index + 1} 筆] 未突破: {raw_bond_name} ({stock_code}) - 股價 {current_price:.2f} < 轉換價 {conv_price}", "DEBUG")

        time.sleep(0.3)  # 避免 API 限制

    # ===== 統計摘要 =====
    log("=" * 50, "INFO")
    log(f"檢查完成！統計摘要:", "INFO")
    log(f"  📊 總筆數: {statistics['total']}", "INFO")
    log(f"  ❌ 股票代碼格式錯誤: {statistics['invalid_code']}", "INFO")
    log(f"  ❌ 轉換價格格式錯誤: {statistics['invalid_price']}", "INFO")
    log(f"  ❌ 無法取得股價: {statistics['price_fetch_fail']}", "INFO")
    log(f"  ✅ 實際檢查: {statistics['checked']}", "INFO")
    log(f"  🎯 發現突破: {statistics['breakthrough']}", "INFO")
    log(f"  ⭕ 未突破: {statistics['no_breakthrough']}", "INFO")
    log("=" * 50, "INFO")

    summary_msg = (
        f"📊 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - 檢查完成："
        f"總 {statistics['total']} 筆，已檢查 {statistics['checked']}，"
        f"突破 {statistics['breakthrough']}，未突破 {statistics['no_breakthrough']}，"
        f"失敗 {statistics['price_fetch_fail']}"
    )

    # ===== 發送 Telegram 通知 =====
    if alert_messages:
        log(f"共發現 {len(alert_messages)} 檔突破，準備發送 Telegram 通知...", "INFO")

        header = "<b>🚀 可轉債突破轉換價清單 🚀</b>\n"
        footer = f"\n📊 檢查時間: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{summary_msg}"

        current_msg = header
        batch_count = 1

        for i, alert in enumerate(alert_messages, 1):
            msg_with_alert = current_msg + f"\n{i}. {alert}\n"

            # Telegram 限制單篇約 4096 字元，安全界線設 3800
            if len(msg_with_alert) + len(footer) > 3800:
                # 達到字數上限，先發送目前累積的訊息
                send_telegram_message(current_msg + footer)
                time.sleep(2)  # 避免被視為洗頻

                # 開啟新的一篇
                batch_count += 1
                current_msg = header + f"\n{i}. {alert}\n"
            else:
                current_msg = msg_with_alert

        # 發送最後剩下的訊息
        if current_msg.strip() != header.strip():
            send_telegram_message(current_msg + footer)

        log(f"Telegram 通知發送完成！(共 {batch_count} 則訊息)", "INFO")
    else:
        log("目前無標的突破轉換價。", "INFO")
        # 即使無突破，也發送一條摘要通知，避免「通知消失」
        send_telegram_message(f"{summary_msg} - 目前無標的突破轉換價。")

    log("程式執行完成！", "INFO")


if __name__ == "__main__":
    main()
