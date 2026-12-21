"""
tasukaru-shinnki の【資料依頼】を検知して
  Gmail下書き作成（jimucenter）→ スプシ照合 → スレッド返信 → :ballot_box_with_check:
"""

import base64
import datetime
from email.mime.text import MIMEText
from email.utils import formataddr

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from sheet_date import filter_by_date
import gspread
from google.oauth2.service_account import Credentials

from fetch_slack_mirai import (
    SLACK_BOT_TOKEN, SLACK_MENTION, CREDENTIALS_FILE, REFRESH_TOKEN_JIMUCENTER,
    get_gmail_service, extract_field, extract_name, normalize,
)

SLACK_CHANNEL_ID = "C07KPLGTDS4"
KEYWORD          = "【資料依頼】"
REACTION         = "ballot_box_with_check"
# これより前の投稿は対象外（導入前の依頼に下書きを作らないため）
START = datetime.datetime(2026, 12, 21, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
LOOKBACK_DAYS = 7

SPREADSHEET_ID = "15UcQb950AOIO--81yY9v-MPBRc-G2Q7t0U5NXq9tmMY"
SHEET_URL      = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/edit?gid=1890993103#gid=1890993103"
COL_COMPANY    = 4  # E列

MAIL_FROM = "tasukaru.jimucenter@gmail.com"
MAIL_CC   = formataddr(("岡菜保", "okanaho@tasukaru39.com"))
SUBJECT   = "【株式会社Tasukaru】資料送付のご案内"
BODY = """\
{company}
{person}

お世話になっております。
株式会社Tasukaruの岡でございます。

この度は弊社からお電話させていただきありがとうございます。
ご案内させていただきました資料をお送りいたします。

【資料】 https://x.gd/Pu5Un

ご不明な点などございましたら、本メールの返信にて岡までお問い合わせください。ご確認のほど、よろしくお願いいたします。

----------------------------------------------------------------------
株式会社Tasukaru　事務センター
メールアドレス：tasukaru.jimucenter@gmail.com
----------------------------------------------------------------------"""


def load_rows():
    creds = Credentials.from_service_account_file(
        CREDENTIALS_FILE, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    return gspread.authorize(creds).open_by_key(SPREADSHEET_ID).worksheet("資料送付").get_all_values()


def is_registered(rows, company, post_ts):
    """投稿日と同じ入力日の行に企業名があるか"""
    records = [{"会社名": r[COL_COMPANY]} for r in rows if len(r) > COL_COMPANY and r[COL_COMPANY].strip()]
    name = normalize(company)
    return bool(name) and any(
        name in c or c in name
        for c in (normalize(r["会社名"]) for r in filter_by_date(records, rows, post_ts)))


def create_draft(company, person, to):
    msg = MIMEText(BODY.format(company=company, person=person), "plain", "utf-8")
    msg["From"], msg["To"], msg["Cc"], msg["Subject"] = MAIL_FROM, to, MAIL_CC, SUBJECT
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    get_gmail_service(REFRESH_TOKEN_JIMUCENTER).users().drafts().create(
        userId="me", body={"message": {"raw": raw}}).execute()


def fetch_targets(client):
    bot_user_id = client.auth_test()["user_id"]
    since = datetime.datetime.now(tz=START.tzinfo) - datetime.timedelta(days=LOOKBACK_DAYS)
    res = client.conversations_history(
        channel=SLACK_CHANNEL_ID, limit=200, oldest=str(max(START, since).timestamp()))
    return [
        m for m in reversed(res.get("messages", []))
        if KEYWORD in m.get("text", "")
        and not any(r.get("name") == REACTION and bot_user_id in r.get("users", [])
                    for r in m.get("reactions", []))
    ]


def process(client, msg, rows):
    text    = msg["text"]
    company = extract_field(text, ["企業名", "会社名", "社名"])
    person  = extract_field(text, ["氏名", "担当者名", "担当者"])
    to      = extract_field(text, ["e-mail", "E-mail", "mail", "メール"])

    if "@" not in to:
        draft_label = ":x: 下書き作成失敗（e-mailが読み取れません）"
    else:
        try:
            create_draft(company or "（会社名）", extract_name(person) if person else "ご担当者 様", to)
            draft_label = ":e-mail: Gmail下書き作成済み"
        except Exception as e:
            print(f"  → 下書き作成失敗: {e}")
            draft_label = ":x: 下書き作成失敗"

    status = (":white_check_mark: スプシ登録済み" if is_registered(rows, company, msg["ts"])
              else ":warning: スプシ未登録（要確認）")
    ts = msg["ts"]
    client.chat_postMessage(
        channel=SLACK_CHANNEL_ID, thread_ts=ts,
        text=f"{SLACK_MENTION}\n【スプシ照合】 {status}　{draft_label}\n※:g:資料送付日：{SHEET_URL}")
    client.reactions_add(channel=SLACK_CHANNEL_ID, timestamp=ts, name=REACTION)
    print(f"  → 処理完了: {draft_label} / {status}")


def main():
    client = WebClient(token=SLACK_BOT_TOKEN)
    try:
        targets = fetch_targets(client)
        print(f"  → 未処理の【資料依頼】: {len(targets)} 件")
        if not targets:
            return
        rows = load_rows()
        for msg in targets:
            process(client, msg, rows)
    except SlackApiError as e:
        print(f"Slack APIエラー: {e.response.get('error')}")


if __name__ == "__main__":
    main()
