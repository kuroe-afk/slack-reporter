"""
株式会社DATAREINさま
Slackから報告を取得 → スプシ照合 →
  【資料】Gmail下書き作成
  【アポ/見込み】クライアント報告用--下書き--へ通知
"""

import os
import re
import base64
import datetime
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from sheet_date import same_day
import gspread
from sheet_alert import notify_sheet_error
from google.oauth2.service_account import Credentials
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

load_dotenv()

SLACK_BOT_TOKEN      = os.getenv("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID     = "C0BP0UGLFEH"   # datarein
SLACK_NOTIFY_CHANNEL = "C0BC7SYFP36"   # クライアント報告用--下書き--

SPREADSHEET_ID          = "1g52sf9OltxFyOQD-IOE4WdkT45bLZW5EeMFqOl6MgnE"
SPREADSHEET_ID_SECURITY = "1OLJNwewnlDhIYA0FKfIfSvDBX9sXQwrVBn0050Cs3bw"
CREDENTIALS_FILE        = "credentials.json"

SLACK_MENTION        = os.getenv("SLACK_MENTION", "")

GMAIL_CLIENT_ID      = os.getenv("GMAIL_CLIENT_ID")
GMAIL_CLIENT_SECRET  = os.getenv("GMAIL_CLIENT_SECRET")
REFRESH_TOKEN_DATAREIN = os.getenv("GMAIL_REFRESH_TOKEN_DATAREIN")

KEYWORDS     = ["【アポ", "【見込み", "【資料"]
FETCH_LIMIT  = 50
LAST_TS_FILE = "last_timestamp_datarein.txt"
SOURCE_CHANNEL_NAME = "datarein"
SHIRYO_SHEET_LINK          = "https://docs.google.com/spreadsheets/d/1g52sf9OltxFyOQD-IOE4WdkT45bLZW5EeMFqOl6MgnE/edit?gid=950486788#gid=950486788"
SHIRYO_SHEET_LINK_SECURITY = "https://docs.google.com/spreadsheets/d/1OLJNwewnlDhIYA0FKfIfSvDBX9sXQwrVBn0050Cs3bw/edit?gid=950486788#gid=950486788"

# ── 資料用Gmail ──
MAIL_FROM_SHIRYO = "datarein@tasukaru39.com"
MAIL_CC_SHIRYO   = "info@datarein-ai.com, okanaho@tasukaru39.com, fujitasouta@datarein-inc.com"
SUBJECT_SHIRYO   = "【株式会社DATAREIN】資料送付のご案内"

BODY_SHIRYO = """\
{company}
{person}

お世話になっております。
株式会社DATAREINの鈴木でございます。

この度は弊社からお電話させていただきありがとうございます。
ご案内させていただきました資料をお送りいたします。

【資料】  https://x.gd/9nue4

ご不明な点などございましたら、本メールの返信にて鈴木までお問い合わせください。
ご確認のほど、よろしくお願いいたします。

--------------------------------------------------------------------------------
株式会社DATAREIN　事務センター
メールアドレス：datarein@tasukaru39.com
--------------------------------------------------------------------------------"""

# セキュリティ案件用（資料リンクが異なる）
BODY_SHIRYO_SECURITY = """\
{company}
{person}

お世話になっております。
株式会社DATAREINの鈴木でございます。

この度は弊社からお電話させていただきありがとうございます。
ご案内させていただきました資料をお送りいたします。

【資料Ⅰ】
https://x.gd/FuxM6

【資料Ⅱ】
https://x.gd/iYRc7

ご不明な点などございましたら、本メールの返信にて鈴木までお問い合わせください。
ご確認のほど、よろしくお願いいたします。

--------------------------------------------------------------------------------
株式会社DATAREIN　事務センター
メールアドレス：datarein@tasukaru39.com
--------------------------------------------------------------------------------"""

# 2027年1月以降は宛名に Hiroto 様を追加する
ADD_HIROTO_FROM = datetime.date(2027, 1, 1)


def mention_line():
    today = datetime.datetime.now(tz=ZoneInfo("Asia/Tokyo")).date()
    return "@鈴木健斗 様\u3000@Hiroto 様" if today >= ADD_HIROTO_FROM else "@鈴木健斗 様"


# ── アポ・見込み用Slack通知テンプレート ──
TEMPLATE_APO = (
    "{mention}\n\n"
    "お世話になっております。\n"
    "下記、アポイント獲得の報告でございます。\n"
    "恐れ入りますが、ご対応のほどよろしくお願いいたします。\n\n"
    "{body}"
)

TEMPLATE_MIKOMI = (
    "{mention}\n\n"
    "お世話になっております。\n"
    "下記、アポイント見込みのご報告でございます。\n"
    "恐れ入りますが、ご対応のほどよろしくお願いいたします。\n\n"
    "{body}"
)


# ── Gmail ──

def get_gmail_service(refresh_token):
    creds = OAuthCredentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=GMAIL_CLIENT_ID,
        client_secret=GMAIL_CLIENT_SECRET,
    )
    creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def create_gmail_draft(service, sender, to, cc, subject, body):
    msg = MIMEMultipart()
    msg["From"]    = sender
    msg["To"]      = to
    msg["Cc"]      = cc
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    service.users().drafts().create(
        userId="me", body={"message": {"raw": raw}}
    ).execute()


# ── スプレッドシート ──

def open_spreadsheet(spreadsheet_id=None):
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    creds  = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=scopes)
    gc     = gspread.authorize(creds)
    return gc.open_by_key(spreadsheet_id or SPREADSHEET_ID)


def load_sheet(ss, sheet_name, company_col, person_col, email_col):
    """ヘッダーは2行目(index=1)、データは3行目(index=2)以降"""
    try:
        rows = ss.worksheet(sheet_name).get_all_values()
    except Exception:
        return []
    # 本体とセキュリティ用で列の並びが違うため、見出しがあれば優先する
    header = rows[1] if len(rows) > 1 else []
    if "氏名" in header:
        person_col = header.index("氏名")
    if "e-mail" in header:
        email_col = header.index("e-mail")
    records = []
    for row in rows[2:]:
        records.append({
            "企業名": row[company_col].strip() if len(row) > company_col else "",
            "氏名":   row[person_col].strip()  if len(row) > person_col  else "",
            "email":  row[email_col].strip()   if len(row) > email_col   else "",
        })
    return records


def normalize(s):
    return re.sub(r'[\s　]', '', s).lower()


def clean_slack_text(text):
    text = re.sub(r'<[^>]+\|([^>]+)>', r'\1', text)
    text = re.sub(r'<(https?://[^>]+)>', r'\1', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('*', '')
    return text


def extract_field(text, labels):
    for label in labels:
        m = re.search(rf'{label}[\s　]*[：:]\s*(.+)', text)
        if m:
            val = m.group(1).strip()
            val = re.sub(r'<[^>]+\|([^>]+)>', r'\1', val)
            val = re.sub(r'<[^>]+>', '', val)
            return val.strip()
    return ""


def extract_name(raw):
    """よみがな・性別・役職等を除去して「〇〇 様」形式に"""
    # よみがな（括弧内）を除去
    name = re.sub(r'[（(][^）)]*[）)]', '', raw).strip()
    # 全角スペース以降（性別・役職等）を切り捨て
    name = name.split('　')[0].strip()
    # 様を除去してから付け直す
    name = re.sub(r'\s*様\s*$', '', name).strip()
    return name + ' 様'


def check_in_sheet(records, text):
    slack_company = normalize(extract_field(text, ["会社名", "企業名", "社名"]))
    slack_person  = normalize(extract_field(text, ["氏名", "担当者名", "担当者"]))
    for rec in records:
        if not rec["企業名"]:
            continue
        if normalize(rec["企業名"]) in slack_company or slack_company in normalize(rec["企業名"]):
            if not rec["氏名"] or normalize(rec["氏名"])[:2] in slack_person or slack_person in normalize(rec["氏名"]):
                return rec
    return None


# ── Slack ──

def fetch_user_name(client, user_id):
    try:
        res = client.users_info(user=user_id)
        profile = res["user"]["profile"]
        return profile.get("display_name") or profile.get("real_name") or user_id
    except SlackApiError:
        return user_id


def load_last_timestamp():
    if os.path.exists(LAST_TS_FILE):
        with open(LAST_TS_FILE, "r") as f:
            return f.read().strip()
    return None


def save_last_timestamp(ts):
    with open(LAST_TS_FILE, "w") as f:
        f.write(str(ts))


def fetch_messages(client):
    last_ts  = load_last_timestamp()
    fetch_ts = datetime.datetime.now(tz=ZoneInfo("Asia/Tokyo")).timestamp()
    if not last_ts:
        print("前回の記録が見つからないため、これ以降の投稿のみを対象にします")
        last_ts = str(fetch_ts)
    else:
        print("前回以降の新着を取得中...")
    response = client.conversations_history(channel=SLACK_CHANNEL_ID, limit=FETCH_LIMIT, oldest=last_ts)
    messages = response.get("messages", [])
    print(f"  → {len(messages)} 件取得")
    return messages, fetch_ts


def filter_messages(messages, bot_user_id):
    filtered = []
    for msg in messages:
        text    = msg.get("text", "")
        matched = [kw for kw in KEYWORDS if kw in text]
        if not matched:
            continue
        reactions = msg.get("reactions", [])
        if any(bot_user_id in r.get("users", []) for r in reactions):
            continue
        filtered.append({
            "投稿日時":           datetime.datetime.fromtimestamp(
                float(msg.get("ts", 0)), tz=ZoneInfo("Asia/Tokyo")
            ).strftime("%Y-%m-%d %H:%M:%S"),
            "投稿者ID":           msg.get("user", "不明"),
            "本文":               text,
            "マッチしたキーワード": "、".join(matched),
            "タイムスタンプ":      msg.get("ts", ""),
        })
    print(f"  → キーワード一致: {len(filtered)} 件")
    return filtered


def extract_body(text, keyword):
    idx = text.find(keyword)
    return text[idx:].strip() if idx != -1 else text


def add_reaction(client, timestamp):
    try:
        client.reactions_add(channel=SLACK_CHANNEL_ID, timestamp=timestamp, name="ballot_box_with_check")
    except SlackApiError as e:
        if e.response.get("error") != "already_reacted":
            print(f"  → リアクション失敗: {e.response.get('error')}")


def post_thread_reply(client, timestamp, sheet_status, draft_status, is_security=False):
    check_label = ":white_check_mark: スプシ登録済み" if sheet_status == "registered" else ":warning: スプシ未登録（要確認）"
    draft_label = ":e-mail: Gmail下書き作成済み" if draft_status == "ok" else ":x: 下書き作成失敗"
    sheet_link  = SHIRYO_SHEET_LINK_SECURITY if is_security else SHIRYO_SHEET_LINK
    text = (
        f"{SLACK_MENTION}\n"
        f"【スプシ照合】 {check_label}　{draft_label}\n"
        f"※:g:資料送付日：{sheet_link}"
    )
    try:
        client.chat_postMessage(channel=SLACK_CHANNEL_ID, text=text, thread_ts=timestamp)
    except SlackApiError as e:
        print(f"  → スレッド返信失敗: {e.response.get('error')}")


def extract_hojin_info(text):
    """【法人情報】以降のテキストを抽出してSlack記法を除去する"""
    idx = text.find("【法人情報】")
    if idx == -1:
        idx = text.find("【資料")
    body = text[idx:].strip() if idx != -1 else text.strip()
    body = clean_slack_text(body)
    return body


def post_shiryo_to_notify(client, msg, poster_name, hojin_body, sheet_status, is_security=False):
    check_label = "✅ スプシ登録済み" if sheet_status == "registered" else "⚠️ スプシ未登録（要確認）"
    try:
        permalink = client.chat_getPermalink(
            channel=SLACK_CHANNEL_ID, message_ts=msg["タイムスタンプ"]
        )["permalink"]
    except Exception:
        permalink = ""
    security_header = "【資料送付】セキュリティ\n————————————————————\n" if is_security else ""
    text = (
        f"{SLACK_MENTION}\n"
        f"*【元チャンネル】* #{SOURCE_CHANNEL_NAME}　"
        f"*【投稿日時】* {msg['投稿日時']}　"
        f"*【投稿者】* {poster_name}　"
        f"*【スプシ照合】* {check_label}\n"
        f"元スレッド：{permalink}\n"
        f"{'─' * 40}\n"
        f"{mention_line()}\n"
        f"お世話になっております。\n"
        f"下記、資料送付をさせていただきましたのでご報告させていただきます。\n"
        f"よろしくお願いいたします。\n\n"
        f"{security_header}"
        f"{hojin_body}"
    )
    try:
        client.chat_postMessage(channel=SLACK_NOTIFY_CHANNEL, text=text)
    except SlackApiError as e:
        print(f"  → 通知チャンネル投稿失敗: {e.response.get('error')}")


def post_to_slack(client, msg, sheet_status, poster_name, draft_text):
    check_label = "✅ スプシ登録済み" if sheet_status == "registered" else "⚠️ スプシ未登録（要確認）"
    try:
        permalink = client.chat_getPermalink(
            channel=SLACK_CHANNEL_ID, message_ts=msg["タイムスタンプ"]
        )["permalink"]
    except Exception:
        permalink = ""
    text = (
        f"*【元チャンネル】* #{SOURCE_CHANNEL_NAME}　"
        f"*【投稿日時】* {msg['投稿日時']}　"
        f"*【投稿者】* {poster_name}　"
        f"*【スプシ照合】* {check_label}\n"
        f"元スレッド：{permalink}\n"
        f"{'─' * 40}\n"
        f"{draft_text}"
    )
    client.chat_postMessage(channel=SLACK_NOTIFY_CHANNEL, text=text)


# ── メイン ──

def main():
    if not SLACK_BOT_TOKEN:
        print("エラー: SLACK_BOT_TOKEN が未設定です")
        return

    slack       = WebClient(token=SLACK_BOT_TOKEN)
    bot_user_id = slack.auth_test()["user_id"]

    print("スプレッドシートを読み込み中...")
    try:
        ss             = open_spreadsheet()
        # 企業名=E(4), 氏名=G(6), email=J(9) / 見込み: 氏名=F(5), email=I(8)
        apo_records    = load_sheet(ss, "アポイント取得企業", company_col=4, person_col=6, email_col=9)
        mikomi_records = load_sheet(ss, "見込み企業",         company_col=4, person_col=5, email_col=8)
        shiryo_records = load_sheet(ss, "資料送付",           company_col=4, person_col=6, email_col=9)
        print(f"  → アポ:{len(apo_records)}件 / 見込み:{len(mikomi_records)}件 / 資料:{len(shiryo_records)}件")
    except Exception as e:
        print(f"スプレッドシート読み込みエラー: {e}")
        notify_sheet_error('DATAREIN', e)
        return

    print("セキュリティ用スプレッドシートを読み込み中...")
    try:
        ss_sec             = open_spreadsheet(SPREADSHEET_ID_SECURITY)
        apo_records_sec    = load_sheet(ss_sec, "アポイント取得企業", company_col=4, person_col=6, email_col=9)
        mikomi_records_sec = load_sheet(ss_sec, "見込み企業",         company_col=4, person_col=5, email_col=8)
        shiryo_records_sec = load_sheet(ss_sec, "資料送付",           company_col=4, person_col=6, email_col=9)
        print(f"  → アポ:{len(apo_records_sec)}件 / 見込み:{len(mikomi_records_sec)}件 / 資料:{len(shiryo_records_sec)}件")
    except Exception as e:
        print(f"セキュリティ用スプレッドシート読み込みエラー: {e}")
        notify_sheet_error('DATAREIN（セキュリティ）', e)
        apo_records_sec = mikomi_records_sec = shiryo_records_sec = []

    print(f"Slackチャンネル {SLACK_CHANNEL_ID} から取得中...")
    try:
        messages, fetch_ts = fetch_messages(slack)
        filtered           = filter_messages(messages, bot_user_id)

        if not filtered:
            print("キーワードに一致する投稿はありませんでした。")
            save_last_timestamp(fetch_ts)
            return

        for msg in filtered:
            text        = msg["本文"]
            poster_name = fetch_user_name(slack, msg["投稿者ID"])
            is_security = "セキュリティ" in text

            try:
                if "【資料" in text:
                    records = same_day(shiryo_records_sec if is_security else shiryo_records,
                                       ss_sec if is_security else ss, msg["タイムスタンプ"]) if (is_security and shiryo_records_sec) or (not is_security and shiryo_records) else []
                    match   = check_in_sheet(records, text)
                    status  = "registered" if match else "unregistered"

                    company    = extract_field(text, ["企業名", "会社名", "社名"]) or "（会社名）"
                    raw_person = extract_field(text, ["氏名", "担当者名", "担当者"])
                    person     = extract_name(raw_person) if raw_person else "（担当者名）"
                    to_email   = extract_field(text, ["e-mail", "mail", "メール", "Email"]) or ""

                    body_template = BODY_SHIRYO_SECURITY if is_security else BODY_SHIRYO
                    body = body_template.format(company=company, person=person)
                    draft_status = "ok"
                    try:
                        gmail_datarein = get_gmail_service(REFRESH_TOKEN_DATAREIN)
                        create_gmail_draft(
                            gmail_datarein,
                            sender=MAIL_FROM_SHIRYO,
                            to=to_email,
                            cc=MAIL_CC_SHIRYO,
                            subject=SUBJECT_SHIRYO,
                            body=body,
                        )
                    except Exception as e:
                        draft_status = "error"
                        print(f"  → Gmail下書き作成失敗: {e}")
                    print(f"  → 【資料】Gmail下書き作成: {company} / {person} / To:{to_email}")
                    hojin_body = extract_hojin_info(text)
                    post_shiryo_to_notify(slack, msg, poster_name, hojin_body, status, is_security=is_security)
                    post_thread_reply(slack, msg["タイムスタンプ"], status, draft_status, is_security=is_security)

                elif "【アポ" in text:
                    records = apo_records_sec if is_security else apo_records
                    match   = check_in_sheet(records, text)
                    status  = "registered" if match else "unregistered"
                    body = clean_slack_text(extract_body(text, "【アポ"))
                    draft_text = TEMPLATE_APO.format(mention=mention_line(), body=body)
                    post_to_slack(slack, msg, status, poster_name, draft_text)
                    print(f"  → 【アポ】Slack下書き投稿")

                elif "【見込み" in text:
                    records = mikomi_records_sec if is_security else mikomi_records
                    match   = check_in_sheet(records, text)
                    status  = "registered" if match else "unregistered"
                    body = clean_slack_text(extract_body(text, "【見込み"))
                    draft_text = TEMPLATE_MIKOMI.format(mention=mention_line(), body=body)
                    post_to_slack(slack, msg, status, poster_name, draft_text)
                    print(f"  → 【見込み】Slack下書き投稿")

                add_reaction(slack, msg["タイムスタンプ"])

            except Exception as e:
                print(f"  → 処理失敗: {e}")

        save_last_timestamp(fetch_ts)
        print("完了！")

    except SlackApiError as e:
        code = e.response.get("error", "不明")
        print(f"Slack APIエラー: {code}")
        if code == "not_in_channel":
            print("→ Botをチャンネルに招待してください（Slackで /invite @kuroe2）")


if __name__ == "__main__":
    main()
