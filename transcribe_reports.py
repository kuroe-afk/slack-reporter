"""
botが参加している全チャンネルの【アポ】【資料】投稿を、一覧スプレッドシートへ転記する。

他の処理は「botのリアクション＝処理済み」と判定するため、ここではリアクションを付けない。
重複は、シートに同じ 案件・企業名・架電日・ステータス があるかで判定する。
"""

import datetime
import html
import os
import re
import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
import gspread
from google.oauth2.service_account import Credentials

from sheet_alert import notify_sheet_error

load_dotenv()

SPREADSHEET_ID = "1i82-utine90fvqrzHQYlS9PleBmXeZUVGhpSpKRvppc"
SHEET_NAME = "シート1"
JST = ZoneInfo("Asia/Tokyo")
START = datetime.datetime(2026, 12, 22, tzinfo=JST)  # これより前の投稿は転記しない
LOOKBACK_DAYS = 7  # 週末や連休、実行の失敗があっても拾えるようにする（重複はしない）
WRITE_FROM_HOUR = 19  # その日の分は19時以降の実行でまとめて記帳する
# 報告の下書き（元の投稿の写し）が流れるチャンネルは除く
EXCLUDE_CHANNELS = {"C0BC7SYFP36"}
TRIGGER = re.compile(r"【\s*(アポ(?!見込)|資料)")


def clean(text):
    text = re.sub(r"<[^<>|]+\|([^<>]*)>", r"\1", text)
    text = re.sub(r"<((?:https?|mailto|tel):[^<>]*)>", r"\1", text)
    text = re.sub(r"<[@#!][^<>]*>", "", text)
    return html.unescape(text).replace("*", "")


def field(text, *labels):
    """「ラベル：値」の行から値を取る（値が空なら次の行は拾わない）"""
    for label in labels:
        m = re.search(rf"(?m)^[\s　・◆■●>]*{label}[ \t　]*[：:][ \t　]*(.*)$", text)
        if m and m.group(1).strip(" \t　-ー"):
            return m.group(1).strip(" \t　")
    return ""


def memo(text):
    m = re.search(r"[＜<【\[]\s*メモ\s*[＞>】\]](.*)", text, re.S)
    return m.group(1).strip() if m else ""


def parse(raw):
    """転記対象なら項目を返す。企業名がない投稿は対象外"""
    text = clean(raw)
    m = TRIGGER.search(text)
    company = field(text, "企業名", "会社名", "社名", "法人名")
    if not m or not company:
        return None
    department = " ".join(v for v in (field(text, "担当部署", "部署"), field(text, "役職")) if v)
    return {
        "status": "アポ" if m.group(1) == "アポ" else "資料送付",
        "company": company,
        "phone": field(text, "電話番号", "電話", "TEL"),
        "email": field(text, "e-mail", "E-mail", "Email", "mail", "メールアドレス", "メール"),
        "hp": field(text, "HP", "ＨＰ", "URL"),
        "person": field(text, "氏名", "担当者名", "ご担当者", "担当者"),
        "department": department,
        "memo": memo(text),
    }


def key(project, company, date, status):
    day = "/".join(str(int(n)) for n in re.findall(r"\d+", date))
    return (project.strip(), re.sub(r"[\s　]", "", company).lower(), day, status)


def collect(client):
    channels, cursor = [], None
    while True:
        res = client.users_conversations(
            types="public_channel,private_channel", exclude_archived=True, limit=200, cursor=cursor)
        channels += res["channels"]
        cursor = res.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break

    since = max(START, datetime.datetime.now(JST) - datetime.timedelta(days=LOOKBACK_DAYS))
    names, rows = {}, []
    for ch in sorted(channels, key=lambda c: c["name"]):
        if ch["id"] in EXCLUDE_CHANNELS:
            continue
        try:
            messages = client.conversations_history(
                channel=ch["id"], oldest=str(since.timestamp()), limit=200)["messages"]
        except SlackApiError as e:
            print(f"  → {ch['name']} 取得失敗: {e.response.get('error')}")
            continue
        time.sleep(1.2)  # レートリミット対策
        for msg in reversed(messages):
            if msg.get("bot_id"):
                continue
            item = parse(msg.get("text", ""))
            if not item:
                continue
            uid = msg.get("user", "")
            if uid not in names:
                try:
                    profile = client.users_info(user=uid)["user"]["profile"]
                    names[uid] = re.split(r"[\s　]+", (profile.get("real_name") or "").strip())[0]
                except SlackApiError:
                    names[uid] = ""
            date = datetime.datetime.fromtimestamp(float(msg["ts"]), JST).strftime("%Y/%m/%d")
            rows.append({**item, "project": ch["name"], "date": date, "poster": names[uid]})
    return rows


def as_text(value):
    """数式として解釈されたり、電話番号の先頭の0が消えたりしないように文字列で入れる"""
    return f"'{value}" if value else ""


def append(items):
    creds = Credentials.from_service_account_file(
        "credentials.json", scopes=["https://www.googleapis.com/auth/spreadsheets"])
    ws = gspread.authorize(creds).open_by_key(SPREADSHEET_ID).worksheet(SHEET_NAME)
    existing = ws.get_all_values()
    seen = {key(r[1], r[3], r[9], r[2]) for r in existing[1:] if len(r) > 9}
    number = max((int(r[0]) for r in existing[1:] if r and r[0].isdigit()), default=0)

    new_rows = []
    for i in items:
        k = key(i["project"], i["company"], i["date"], i["status"])
        if k in seen:
            continue
        seen.add(k)
        number += 1
        new_rows.append([
            number, as_text(i["project"]), i["status"], as_text(i["company"]), as_text(i["phone"]),
            as_text(i["email"]), as_text(i["hp"]), as_text(i["person"]), as_text(i["department"]),
            i["date"], as_text(i["poster"]), as_text(i["memo"]),
        ])
    if new_rows:
        ws.append_rows(new_rows, value_input_option="USER_ENTERED", table_range="A1")
    print(f"  → 転記: {len(new_rows)} 件（対象 {len(items)} 件）")


def main():
    if datetime.datetime.now(JST).hour < WRITE_FROM_HOUR:
        print(f"  → {WRITE_FROM_HOUR}時以降にまとめて記帳します")
        return
    token = os.getenv("SLACK_BOT_TOKEN")
    if not token:
        print("エラー: SLACK_BOT_TOKEN が未設定です")
        return
    client = WebClient(token=token)
    client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))
    items = collect(client)
    if not items:
        print("  → 転記対象の投稿はありません")
        return
    try:
        append(items)
    except Exception as e:
        print(f"スプレッドシートエラー: {e!r}")
        notify_sheet_error("アポ・資料の転記先", e)


if __name__ == "__main__":
    main()
