# -*- coding: utf-8 -*-
import json
import math
import os
from datetime import datetime, timedelta, timezone

import gspread
import pandas as pd
from FinMind.data import DataLoader
from google.oauth2.service_account import Credentials
from gspread_dataframe import set_with_dataframe

# ==========================================
# 1. 參數設定區（優先讀取環境變數 / GitHub Secrets）
# ==========================================
RECENT_DAYS = int(os.getenv("RECENT_DAYS", "80"))
LOOKBACK_CALENDAR_DAYS = int(os.getenv("LOOKBACK_CALENDAR_DAYS", str(max(150, RECENT_DAYS * 3))))
FINMIND_TOKEN = os.getenv("FINMIND_TOKEN", "").strip()
SPREADSHEET_NAME = os.getenv("SPREADSHEET_NAME", "關卡價").strip()
DAILY_SHEET_NAME = os.getenv("DAILY_SHEET_NAME", "Daily").strip()
SUMMARY_SHEET_NAME = os.getenv("SUMMARY_SHEET_NAME", "日").strip()
GCP_SA_JSON = os.getenv("GCP_SA_JSON", "").strip()
SERVICE_ACCOUNT_FILE = os.getenv("SERVICE_ACCOUNT_FILE", "").strip()
MERGE_NIGHT_SESSION = os.getenv("MERGE_NIGHT_SESSION", "false").strip().lower() in ("1", "true", "yes")


def get_default_start_date(lookback_days: int) -> str:
    """以台北時區 (UTC+8) 推算起始抓取日期"""
    tz_tw = timezone(timedelta(hours=8))
    start_dt = datetime.now(tz_tw) - timedelta(days=lookback_days)
    return start_dt.strftime("%Y-%m-%d")


def load_credentials(scopes: list[str]) -> Credentials:
    """優先從環境變數 GCP_SA_JSON 載入憑證，其次才使用本機檔案路徑"""
    if GCP_SA_JSON:
        info = json.loads(GCP_SA_JSON)
        return Credentials.from_service_account_info(info, scopes=scopes)

    if SERVICE_ACCOUNT_FILE and os.path.exists(SERVICE_ACCOUNT_FILE):
        return Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=scopes)

    raise RuntimeError(
        "找不到 Google Service Account 憑證：請在 GitHub Secrets 設定 GCP_SA_JSON。"
    )


def fetch_tx_daily_near_month(
    start_date: str,
    recent_days: int = 80,
    merge_night: bool = False,
    token: str = "",
) -> pd.DataFrame:
    """抓取台指期 (TX) 近月每日 OHLC 資料"""
    dl = DataLoader()
    if token:
        dl.login_by_token(api_token=token)

    raw = dl.taiwan_futures_daily(futures_id="TX", start_date=start_date)
    if raw is None or raw.empty:
        raise RuntimeError(f"FinMind 未回傳任何 TX 期貨資料（start_date={start_date}），請檢查日期或 API 額度。")

    df = raw.copy()
    df["date_str"] = pd.to_datetime(df["date"]).dt.strftime("%Y/%m/%d")
    df["contract_date"] = df["contract_date"].astype(str).str.strip()

    # 排除跨月價差（含 '/'），優先保留標準 6 碼年月合約（如 202612）
    df = df[~df["contract_date"].str.contains("/", na=False)]
    monthly_df = df[df["contract_date"].str.match(r"^\d{6}$", na=False)]
    if not monthly_df.empty:
        df = monthly_df

    if not merge_night:
        df = df[df["trading_session"] == "position"]

    rows = []
    for date_key, grp in df.groupby("date_str", sort=True):
        near_month = grp["contract_date"].min()
        near_grp = grp[grp["contract_date"] == near_month]

        high_val = pd.to_numeric(near_grp["max"], errors="coerce").max()
        low_val = pd.to_numeric(near_grp["min"], errors="coerce").min()

        pos_grp = near_grp[near_grp["trading_session"] == "position"]
        base_grp = pos_grp if not pos_grp.empty else near_grp
        open_val = pd.to_numeric(base_grp["open"], errors="coerce").iloc[0]
        close_val = pd.to_numeric(base_grp["close"], errors="coerce").iloc[-1]

        if pd.notna(open_val) and pd.notna(high_val) and pd.notna(low_val) and pd.notna(close_val):
            rows.append(
                {
                    "Date": date_key,
                    "Open": int(round(open_val)),
                    "High": int(round(high_val)),
                    "Low": int(round(low_val)),
                    "Close": int(round(close_val)),
                }
            )

    daily_df = pd.DataFrame(rows)
    if daily_df.empty:
        raise RuntimeError("整理後無可用的每日近月 K 線資料。")

    return daily_df.tail(recent_days).reset_index(drop=True)


def calculate_gas_span_metrics(daily_df: pd.DataFrame) -> pd.DataFrame:
    """完全依照原本 GAS 邏輯計算 Span、Cost 與 20 日震幅指標"""
    df = daily_df.copy()
    df["Span"] = df["High"] - df["Low"]
    df["Cost"] = (df["High"] + df["Low"]) / 2.0

    spans = df["Span"].tolist()
    rolling_ma = []
    rolling_min = []
    rolling_max = []
    small_span = []
    large_span = []

    for i in range(len(spans)):
        window = spans[max(0, i - 19) : i + 1]
        mean_val = math.floor(sum(window) / len(window))
        min_val = min(window)
        max_val = max(window)
        s_val = math.floor((min_val + mean_val) / 2)
        l_val = math.floor((max_val + mean_val) / 2)

        rolling_ma.append(mean_val)
        rolling_min.append(min_val)
        rolling_max.append(max_val)
        small_span.append(s_val)
        large_span.append(l_val)

    df["20DailySpanMa"] = rolling_ma
    df["最小震幅"] = rolling_min
    df["小震幅"] = small_span
    df["平均震幅"] = rolling_ma
    df["大震幅"] = large_span
    df["最大震幅"] = rolling_max

    headers = [
        "Date",
        "Open",
        "High",
        "Low",
        "Close",
        "Span",
        "Cost",
        "20DailySpanMa",
        "最小震幅",
        "小震幅",
        "平均震幅",
        "大震幅",
        "最大震幅",
    ]
    return df[headers]


def export_to_google_sheets(calc_df: pd.DataFrame) -> None:
    """寫入 Daily 分表，並將最後一筆日期與 5 個震幅欄位填入『日』分表指定儲存格"""
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = load_credentials(scopes)
    client = gspread.authorize(creds)
    spreadsheet = client.open(SPREADSHEET_NAME)

    try:
        daily_ws = spreadsheet.worksheet(DAILY_SHEET_NAME)
        daily_ws.clear()
    except gspread.WorksheetNotFound:
        daily_ws = spreadsheet.add_worksheet(title=DAILY_SHEET_NAME, rows=200, cols=20)

    set_with_dataframe(daily_ws, calc_df, include_index=False, resize=True)

    final_row = calc_df.iloc[-1]
    last_five = [
        int(final_row["最小震幅"]),
        int(final_row["小震幅"]),
        int(final_row["平均震幅"]),
        int(final_row["大震幅"]),
        int(final_row["最大震幅"]),
    ]
    last_date = str(final_row["Date"])

    try:
        summary_ws = spreadsheet.worksheet(SUMMARY_SHEET_NAME)
    except gspread.WorksheetNotFound:
        summary_ws = spreadsheet.add_worksheet(title=SUMMARY_SHEET_NAME, rows=100, cols=20)

    summary_ws.update([[last_five[0]]], "B33")
    summary_ws.update([[last_five[1]]], "B31")
    summary_ws.update([[last_five[2]]], "B29")
    summary_ws.update([[last_five[3]]], "B27")
    summary_ws.update([[last_five[4]]], "B25")
    summary_ws.update([[last_date]], "B23")


def main() -> None:
    start_date = os.getenv("START_DATE", "").strip() or get_default_start_date(LOOKBACK_CALENDAR_DAYS)
    print(
        f"開始抓取 TX 日K資料 | start_date={start_date} | "
        f"recent_days={RECENT_DAYS} | merge_night={MERGE_NIGHT_SESSION}"
    )

    daily_df = fetch_tx_daily_near_month(
        start_date=start_date,
        recent_days=RECENT_DAYS,
        merge_night=MERGE_NIGHT_SESSION,
        token=FINMIND_TOKEN,
    )
    calc_df = calculate_gas_span_metrics(daily_df)
    export_to_google_sheets(calc_df)
    print(f"完成！共寫入 {len(calc_df)} 筆每日資料，最新日期：{calc_df.iloc[-1]['Date']}")


if __name__ == "__main__":
    main()
