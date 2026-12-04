"""
架電案件サマリーメッセージ → スプレッドシート〇入力
平日11:00 JST に実行
sangosama-業務連絡・事務専用チャンネルに届いた架電案件一覧を読み取り、
スプシC列のチャンネルIDと照合して当日列に〇を入力する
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

# 架電案件一覧が届くチャンネル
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
    """セルの日付表記を 'M/D' 形式に正規化"""
    v = str(cell_value).strip()
    m = re.match(r'(\d{1,2}/\d{1,2})', v)
    if m:
        return m.group(1)
    m2 = re.match(r'\d{4}/0?(\d+)/0?(\d+)', v)
    if m2:
        return f"{int(m2.group(1))}/{int(m2.group(2))}"
    return v


def get_today_summary_channel_names(client, today_oldest):
    """架電案件一覧メッセージから案件名（チャンネル名）リストを取得"""
    channel_names = []
    for ch_id in SUMMARY_CHANNELS:
        try:
            res = client.conversations_history(
                channel=ch_id, oldest=str(today_oldest), limit=50)
            for msg in res.get("messages", []):
                text = msg.get("text", "")
                if SUMMARY_HEADER not in text:
                    continue
                # 「・案件名　@〇〇」の案件名部分を抽出
                for line in text.splitlines():
                    m = re.match(r'[・•]\s*(.+?)[　\s]', line)
                    if m:
                        name = m.group(1).strip()
                        if name and name not in channel_names:
                            channel_names.append(name)
                print(f"  → {ch_id} から {len(channel_names)} 件の案件名を取得")
                break
        except SlackApiError as e:
            print(f"  → {ch_id} 取得失敗: {e.response.get('error')}")
    return channel_names


def build_channel_name_to_id_map(client):
    """Slack APIでチャンネル名→チャンネルIDのマップを作成"""
    name_to_id = {}
    cursor = None
    while True:
        kwargs = {"exclude_archived": True, "types": "public_channel,private_channel", "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        try:
            res = client.conversations_list(**kwargs)
        except SlackApiError as e:
            print(f"  → チャンネル一覧取得失敗: {e.response.get('error')}")
            break
        for ch in res.get("channels", []):
            name_to_id[ch.get("name", "")] = ch["id"]
        cursor = res.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return name_to_id


def build_maps(all_values):
    """日付列インデックスとチャンネルID→行インデックスのマップを作成"""
    header_row = all_values[0]
    date_col_map = {}
    for col_idx, cell in enumerate(header_row):
        nd = normalize_date(cell)
        if nd and nd not in date_col_map:
            date_col_map[nd] = col_idx

    # C列（index=2）のチャンネルIDで行を引く
    channel_id_row_map = {}
    for row_idx, row in enumerate(all_values):
        if row_idx == 0:
            continue
        ch_id = row[2].strip() if len(row) > 2 else ""
        if ch_id and ch_id not in channel_id_row_map:
            channel_id_row_map[ch_id] = row_idx

    return date_col_map, channel_id_row_map


def main():
    if not SLACK_BOT_TOKEN:
        print("Error: SLACK_BOT_TOKEN not set")
        return

    slack = WebClient(token=SLACK_BOT_TOKEN)
    today = datetime.datetime.now(tz=JST)
    today_str = f"{today.month}/{today.day}"
    weekday = today.weekday()  # 0=月, 6=日

    if weekday >= 5:
        print(f"今日は週末（{today_str}）のためスキップします")
        return

    print(f"架電〇入力: {today_str}")

    today_oldest = today.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    # 架電案件一覧から案件名（チャンネル名）を取得
    print("架電案件一覧メッセージを取得中...")
    channel_names = get_today_summary_channel_names(slack, today_oldest)
    if not channel_names:
        print("今日の架電案件一覧メッセージが見つかりませんでした。")
        return
    print(f"  → 案件名: {channel_names}")

    # チャンネル名→IDのマップを作成
    print("チャンネル名→IDを変換中...")
    name_to_id = build_channel_name_to_id_map(slack)
    target_channel_ids = []
    for name in channel_names:
        ch_id = name_to_id.get(name)
        if ch_id:
            target_channel_ids.append(ch_id)
            print(f"  → {name}: {ch_id}")
        else:
            print(f"  → {name}: チャンネルID不明（スキップ）")

    if not target_channel_ids:
        print("照合できるチャンネルIDがありませんでした。")
        return

    # スプレッドシート読み込み
    print("スプレッドシートを読み込み中...")
    ws = open_sheet()
    all_values = ws.get_all_values()
    date_col_map, channel_id_row_map = build_maps(all_values)

    if today_str not in date_col_map:
        print(f"スプレッドシートに {today_str} の列が存在しません。スキップします。")
        return

    col_idx = date_col_map[today_str]
    print(f"  {today_str} → 列 {col_idx + 1}")

    # 〇を入力
    updates = []
    for ch_id in target_channel_ids:
        row_idx = channel_id_row_map.get(ch_id)
        if row_idx is None:
            print(f"  {ch_id}: スプシC列に見つかりません（スキップ）")
            continue

        current = all_values[row_idx][col_idx] if col_idx < len(all_values[row_idx]) else ""
        if current == "〇":
            print(f"  行{row_idx + 1}: 既に〇（スキップ）")
            continue

        r = row_idx + 1
        c = col_idx + 1
        updates.append({
            "range": gspread.utils.rowcol_to_a1(r, c),
            "values": [["〇"]],
        })
        anken_name = all_values[row_idx][1] if len(all_values[row_idx]) > 1 else ch_id
        print(f"  {anken_name}: 〇 を入力 (行{r}列{c})")

    if updates:
        print(f"\n{len(updates)} セルを更新中...")
        ws.batch_update(updates)
        print("完了！")
    else:
        print("\n更新対象なし。")


if __name__ == "__main__":
    main()
