"""
架電〇入力 遡り補完スクリプト
sangosama-業務連絡・事務専用チャンネルの過去の架電案件一覧メッセージを読み取り、
メッセージの投稿日付に対応するスプシ列に〇を入力する
"""

import os
import re
import datetime
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials
from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv()

SLACK_BOT_TOKEN  = os.getenv("SLACK_BOT_TOKEN")
SPREADSHEET_ID   = "1xbvLkaaTE2X9NSSprjRJIAUflhJYvO6t0IdR9abHKKU"
SHEET_GID        = 762448710
CREDENTIALS_FILE = "credentials.json"

JST = ZoneInfo("Asia/Tokyo")

SUMMARY_CHANNELS = [
    "C065MRTNNUA",  # sangosama-業務連絡
    "C07DE0GFZPV",  # 事務専用チャンネル
]

SUMMARY_HEADER = "本日の架電案件一覧です。"


def open_sheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=scopes)
    gc = gspread.authorize(creds)
    ss = gc.open_by_key(SPREADSHEET_ID)
    for ws in ss.worksheets():
        if ws.id == SHEET_GID:
            return ws
    raise Exception(f"シートが見つかりません (GID: {SHEET_GID})")


def normalize_date(cell_value):
    v = str(cell_value).strip()
    m = re.match(r'(\d{1,2}/\d{1,2})', v)
    if m:
        return m.group(1)
    m2 = re.match(r'\d{4}/0?(\d+)/0?(\d+)', v)
    if m2:
        return f"{int(m2.group(1))}/{int(m2.group(2))}"
    return v


def build_maps(all_values):
    header_row = all_values[0]
    date_col_map = {}
    for col_idx, cell in enumerate(header_row):
        nd = normalize_date(cell)
        if nd and nd not in date_col_map:
            date_col_map[nd] = col_idx

    # C列（index=2）のSlack案件名で行を引く
    name_row_map = {}
    for row_idx, row in enumerate(all_values):
        if row_idx == 0:
            continue
        slack_name = row[2].strip() if len(row) > 2 else ""
        if slack_name and slack_name not in name_row_map:
            name_row_map[slack_name] = row_idx

    return date_col_map, name_row_map


def fetch_all_summary_messages(client, oldest_dt):
    """過去の架電案件一覧メッセージを日付→案件名リストで返す"""
    date_to_names = {}
    oldest_ts = str(oldest_dt.timestamp())

    for ch_id in SUMMARY_CHANNELS:
        try:
            res = client.conversations_history(
                channel=ch_id, oldest=oldest_ts, limit=200)
            msgs = res.get("messages", [])
        except SlackApiError as e:
            print(f"  → {ch_id} 取得失敗: {e.response.get('error')}")
            continue

        for msg in msgs:
            if SUMMARY_HEADER not in msg.get("text", ""):
                continue
            # メッセージの投稿日付を取得
            ts = float(msg.get("ts", 0))
            dt = datetime.datetime.fromtimestamp(ts, tz=JST)
            date_str = f"{dt.month}/{dt.day}"

            names = []
            for line in msg["text"].splitlines():
                m = re.match(r'[・•]\s*(.+?)[　\s]', line)
                if m:
                    name = m.group(1).strip()
                    if name and name not in names:
                        names.append(name)

            if names:
                if date_str not in date_to_names:
                    date_to_names[date_str] = []
                for name in names:
                    if name not in date_to_names[date_str]:
                        date_to_names[date_str].append(name)
                print(f"  → {date_str}（{ch_id}）: {names}")

    return date_to_names


def main():
    if not SLACK_BOT_TOKEN:
        print("Error: SLACK_BOT_TOKEN not set")
        return

    slack = WebClient(token=SLACK_BOT_TOKEN)

    # 11月1日から昨日まで
    jst_now = datetime.datetime.now(tz=JST)
    oldest_dt = datetime.datetime(2026, 11, 1, 0, 0, 0, tzinfo=JST)
    yesterday = jst_now - datetime.timedelta(days=1)
    print(f"遡り期間: 11/1 〜 {yesterday.month}/{yesterday.day}")

    print("過去の架電案件一覧メッセージを取得中...")
    date_to_names = fetch_all_summary_messages(slack, oldest_dt)

    if not date_to_names:
        print("対象メッセージが見つかりませんでした。")
        return

    print(f"\nスプレッドシートを読み込み中...")
    ws = open_sheet()
    all_values = ws.get_all_values()
    date_col_map, name_row_map = build_maps(all_values)

    updates = []
    for date_str, names in sorted(date_to_names.items(), key=lambda x: [int(n) for n in x[0].split("/")]):
        if date_str not in date_col_map:
            print(f"  {date_str}: スプシに列なし（スキップ）")
            continue
        col_idx = date_col_map[date_str]

        for name in names:
            row_idx = name_row_map.get(name)
            if row_idx is None:
                print(f"  {date_str} / {name}: C列に見つかりません（スキップ）")
                continue

            current = all_values[row_idx][col_idx] if col_idx < len(all_values[row_idx]) else ""
            if current == "〇":
                print(f"  {date_str} / {name}: 既に〇（スキップ）")
                continue

            r = row_idx + 1
            c = col_idx + 1
            updates.append({
                "range": gspread.utils.rowcol_to_a1(r, c),
                "values": [["〇"]],
            })
            anken_name = all_values[row_idx][1] if len(all_values[row_idx]) > 1 else name
            print(f"  {date_str} / {anken_name}: 〇 を入力 (行{r}列{c})")

    if updates:
        print(f"\n{len(updates)} セルを更新中...")
        ws.batch_update(updates)
        print("完了！")
    else:
        print("\n更新対象なし。")


if __name__ == "__main__":
    main()
