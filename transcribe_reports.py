"""
botが参加している全チャンネルの【アポ】【資料】投稿を、一覧スプレッドシートへ転記する。

他の処理は「botのリアクション＝処理済み」と判定するため、ここではリアクションを付けない。
同じ内容が入力済みなら入力しない（判定は judge を参照）。
入力しなかったもの・迷うものは、クライアント報告用--下書き--へ報告する。
報告を繰り返さないように、処理した投稿は STATE_FILE に記録する。
"""

import datetime
import html
import json
import os
import re
import time
import unicodedata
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
REPORT_CHANNEL = "C0BC7SYFP36"  # クライアント報告用--下書き--
STATE_FILE = "last_timestamp_transcribe.txt"  # この名前のファイルは定期実行が保存してくれる
# この語を含むシート上の案件名のうち、架電日が最も新しいものを使う（該当がなければチャンネル名）
PROJECT_KEYWORDS = {"サムライズさま": "サムライズ", "datarein": "DATAREIN",
                    "migaru-テラミル": "テラミル", "sangosama-clinks": "CLINKS",
                    "tasukaru-shinnki": "Tasukaru運用シート"}
# Slackの表示名に苗字と名前の区切りがない人
SURNAMES = ("野田", "内海", "松野", "羽成", "遠藤", "山田", "津田", "鷲尾", "藤田", "向井", "野村", "山内")
TRIGGER = re.compile(r"【\s*(アポ(?!見込)|資料(?:送付|依頼|】))")


def clean(text):
    text = re.sub(r"<[^<>|]+\|([^<>]*)>", r"\1", text)
    text = re.sub(r"<((?:https?|mailto|tel):[^<>]*)>", r"\1", text)
    text = re.sub(r"<[@#!][^<>]*>", "", text)
    return html.unescape(text).replace("*", "")


def field(text, *labels):
    """「ラベル：値」または「■【ラベル】値」の行から値を取る（値が空なら次の行は拾わない）"""
    head = r"(?m)^[ \t　・◆■□●>]*"
    for label in labels:
        for pattern in (rf"{head}{label}[ \t　]*[：:](.*)$", rf"{head}【[ \t　]*{label}[ \t　]*】[ \t　]*[：:]?(.*)$"):
            m = re.search(pattern, text)
            if m and m.group(1).strip(" \t　-ー"):
                return m.group(1).strip(" \t　")
    return ""


PHONE_LABEL = r"(?:固定|携帯|会社|直通|代表)?[ \t　]*(?:電話番号|電話|TEL|携帯番号|携帯|固定番号)"
PHONE_NUMBER = r"[(（]?0\d{0,4}[)）]?[\-‐ー−－ ]?\d{1,4}[\-‐ー−－ ]?\d{3,4}"


def phone_numbers(text):
    """電話の行（と、番号だけが続く次の行）にある番号を全部拾う"""
    numbers, in_phone = [], False
    for line in text.split("\n"):
        labeled = re.match(rf"^[ \t　・◆■□●>]*【?[ \t　]*{PHONE_LABEL}", line, re.I)
        in_phone = bool(labeled) or (in_phone and bool(re.match(r"^[ \t　/／（(]*[0０]", line)))
        if in_phone:
            numbers += [n.strip() for n in re.findall(PHONE_NUMBER, unicodedata.normalize("NFKC", line))]
    return list(dict.fromkeys(numbers))


def preferred_phone(numbers):
    """固定電話と携帯電話の両方があれば固定電話を選ぶ"""
    landlines = [n for n in numbers if not re.match(r"0[789]0", re.sub(r"\D", "", n))]
    return (landlines or numbers or [""])[0]


def memo(text):
    m = re.search(r"[＜<【\[]\s*メモ\s*[＞>】\]](.*)", text, re.S)
    return m.group(1).strip() if m else field(text, "備考")


def parse(raw):
    """転記対象なら項目を返す。企業名がない投稿は対象外"""
    text = clean(raw)
    m = TRIGGER.search(text)
    company = field(text, "企業名", "会社名", "社名", "法人名")
    if not m:
        return None
    department = " ".join(v for v in (field(text, "担当部署", "部署"), field(text, "役職")) if v)
    numbers = phone_numbers(text)
    return {
        "status": "アポ" if m.group(1).startswith("アポ") else "資料送付",
        "company": company,
        "phone": preferred_phone(numbers) or field(text, "電話番号", "電話", "TEL"),
        "all_phones": " ".join(numbers),
        "email": field(text, "e-mail", "E-mail", "Email", "mail", "メールアドレス", "メール"),
        "hp": field(text, "HP", "ＨＰ", "URL"),
        "person": field(text, "氏名", "名前", "担当者名", "ご担当者", "担当者"),
        "department": department,
        "memo": memo(text),
    }


def surname(name):
    name = name.strip()
    first = re.split(r"[\s　]+", name)[0]
    return next((s for s in SURNAMES if first.startswith(s)), first)


def norm_company(name):
    name = unicodedata.normalize("NFKC", name)
    short = re.sub(r"株式会社|有限会社|\(株\)|\(有\)|\(.*?\)|\s", "", name).lower()
    return short or name.lower()


def phones(value):
    found = re.findall(r"\d[\d\-‐ー()]{7,}\d", unicodedata.normalize("NFKC", value))
    return {d for d in (re.sub(r"\D", "", f) for f in found) if len(d) >= 9}


def to_date(value):
    m = re.search(r"(\d{4})[/\-.年](\d{1,2})[/\-.月](\d{1,2})", value)
    try:
        return datetime.date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def emails(value):
    return set(re.findall(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+", value.lower()))


def judge(item, records):
    """(入力するか, 報告する理由) を返す

    入力しない: 同じ日の重複、または日付が違っても案件・企業・ステータス・連絡先が同じもの
    迷うもの  : 入力したうえで理由を報告する
    """
    day = to_date(item["date"])
    name = norm_company(item["company"])
    numbers, mails = phones(item.get("all_phones") or item["phone"]), emails(item["email"])

    def same_contact(r):
        return bool(numbers & r["phones"] or mails & r["emails"])

    def when(r):
        return f"{r['date']:%Y/%m/%d}" if r["date"] else "日付なし"

    same_name = [r for r in records if r["name"] == name]
    for r in same_name:
        if r["status"] == item["status"] and r["date"] == day:
            return False, f"同じ日に入力済みのため入力していません（{r['project']}）"
    for r in same_name:
        if r["status"] == item["status"] and r["project"] == item["project"] and same_contact(r):
            return False, f"{when(r)}に同じ内容が入力済みのため入力していません"
    for r in records:
        if r["date"] == day and r["status"] == item["status"] and numbers & r["phones"]:
            return False, f"同じ日に同じ電話番号が入力済みのため入力していません（シート上は「{r['company']}」）"

    similar = same_name or [r for r in records if same_contact(r)]
    if similar:
        r = max(similar, key=lambda r: r["date"] or datetime.date.min)
        what = "同じ企業" if same_name else f"同じ連絡先（シート上は「{r['company']}」）"
        return True, f"入力しましたが、{what}が{when(r)}にもあります（{r['project']}・{r['status']}）"
    return True, ""


def record(project, company, phone, email, date, status):
    return {"project": project, "company": company, "name": norm_company(company),
            "phones": phones(phone), "emails": emails(email), "date": to_date(date), "status": status}


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def save_state(done):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(done[-2000:], f)


def collect(client, done=()):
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
            post_id = f"{ch['id']}:{msg['ts']}"
            if not item or post_id in done:
                continue
            uid = msg.get("user", "")
            if uid not in names:
                try:
                    profile = client.users_info(user=uid)["user"]["profile"]
                    names[uid] = surname(profile.get("real_name") or "")
                except SlackApiError:
                    names[uid] = ""
            date = datetime.datetime.fromtimestamp(float(msg["ts"]), JST).strftime("%Y/%m/%d")
            rows.append({**item, "project": ch["name"], "date": date,
                         "poster": names[uid], "id": post_id,
                         "link": f"https://tasukaruhq.slack.com/archives/{ch['id']}/p{msg['ts'].replace('.', '')}"})
    return rows


def as_text(value):
    """数式として解釈されたり、電話番号の先頭の0が消えたりしないように文字列で入れる"""
    return f"'{value}" if value else ""


def open_sheet():
    creds = Credentials.from_service_account_file(
        "credentials.json", scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return gspread.authorize(creds).open_by_key(SPREADSHEET_ID).worksheet(SHEET_NAME)


def project_name(channel, records):
    keyword = PROJECT_KEYWORDS.get(channel)
    matches = [r for r in records if keyword and keyword in r["project"] and r["date"]]
    return max(matches, key=lambda r: r["date"])["project"] if matches else channel


def plan(items, existing):
    """追記する行と、報告する内容を組み立てる"""
    records = [record(r[1], r[3], r[4], r[5], r[9], r[2]) for r in existing[1:] if len(r) > 9]
    number = max((int(r[0]) for r in existing[1:] if r and r[0].isdigit()), default=0)
    items = [{**i, "project": project_name(i["project"], records)} for i in items]
    new_rows, notes = [], []
    for i in items:
        if not i["company"]:
            notes.append((i, "企業名が読み取れないため入力していません"))
            continue
        write, reason = judge(i, records)
        if reason:
            notes.append((i, reason))
        if not write:
            continue
        records.append(record(i["project"], i["company"], i["phone"], i["email"], i["date"], i["status"]))
        number += 1
        new_rows.append([
            number, as_text(i["project"]), i["status"], as_text(i["company"]), as_text(i["phone"]),
            as_text(i["email"]), as_text(i["hp"]), as_text(i["person"]), as_text(i["department"]),
            i["date"], as_text(i["poster"]), as_text(i["memo"]),
        ])
    return new_rows, notes


def report(client, notes, count):
    lines = [f"・{i['company'] or '（企業名なし）'}（{i['project']}・{i['status']}・{i['date']}）\n　{reason}\n　{i['link']}"
             for i, reason in notes]
    for start in range(0, len(lines), 15):
        client.chat_postMessage(
            channel=REPORT_CHANNEL, unfurl_links=False,
            text=f"{os.getenv('SLACK_MENTION', '')}\n【アポ・資料の記帳】{count}件を記帳しました。下記はご確認ください。\n"
                 + "\n".join(lines[start:start + 15]))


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
    done = load_state()
    items = collect(client, set(done))
    if not items:
        print("  → 転記対象の投稿はありません")
        return
    try:
        ws = open_sheet()
        new_rows, notes = plan(items, ws.get_all_values())
        if new_rows:
            ws.append_rows(new_rows, value_input_option="USER_ENTERED", table_range="A1")
    except Exception as e:
        print(f"スプレッドシートエラー: {e!r}")
        notify_sheet_error("アポ・資料の転記先", e, role="編集者")
        return
    save_state(done + [i["id"] for i in items])
    print(f"  → 記帳: {len(new_rows)} 件 / 報告: {len(notes)} 件")
    if notes:
        try:
            report(client, notes, len(new_rows))
        except SlackApiError as e:
            print(f"  → 報告の投稿に失敗: {e.response.get('error')}")


if __name__ == "__main__":
    main()
