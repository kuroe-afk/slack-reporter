"""スプレッドシートを開けないとき、クライアント報告用--下書き--へ通知する"""

import os
import time

import gspread
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

NOTIFY_CHANNEL   = "C0BC7SYFP36"  # クライアント報告用--下書き--
SERVICE_ACCOUNT  = "slack-reporter@seraphic-gate-499308-a4.iam.gserviceaccount.com"
REPEAT_HOURS     = 6


def _reason(error):
    """一時的な混雑などは通知しない（None）。権限・存在しない場合だけ理由を返す"""
    if isinstance(error, PermissionError):
        return "アクセス権がありません"
    if isinstance(error, gspread.exceptions.SpreadsheetNotFound):
        return "スプレッドシートが見つからない、またはアクセス権がありません"
    if isinstance(error, gspread.exceptions.APIError):
        status = getattr(error.response, "status_code", None)
        if status in (403, 404):
            return f"アクセスできません（エラーコード {status}）"
    return None


def notify_sheet_error(name, error, role="閲覧者"):
    reason = _reason(error)
    token = os.getenv("SLACK_BOT_TOKEN")
    if not reason or not token:
        return
    client = WebClient(token=token)
    client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))
    marker = f"【スプシ接続エラー：{name}】"
    try:
        recent = client.conversations_history(
            channel=NOTIFY_CHANNEL, limit=100,
            oldest=str(time.time() - REPEAT_HOURS * 3600)).get("messages", [])
        if any(marker in m.get("text", "") for m in recent):
            return
    except SlackApiError as e:
        # 確認できないまま送ると何度も通知してしまうので、次回の実行にまわす
        print(f"  → 通知済みかを確認できません: {e.response.get('error')}")
        if e.response.get("error") == "ratelimited":
            return
    text = (
        f"{os.getenv('SLACK_MENTION', '')}\n"
        f":warning: {marker}\n"
        f"スプレッドシートを開けないため、{name}の報告の自動処理ができていません。\n"
        f"原因：{reason}\n"
        f"対応：スプレッドシートの共有に、下記を「{role}」で追加してください。\n"
        f"`{SERVICE_ACCOUNT}`\n"
        f"※復旧するまで約{REPEAT_HOURS}時間おきにお知らせします。"
    )
    try:
        client.chat_postMessage(channel=NOTIFY_CHANNEL, text=text)
    except SlackApiError as e:
        print(f"  → スプシ接続エラーの通知に失敗: {e.response.get('error')}")
