"""資料送付の照合を「架電日（入力日）が投稿日と同じ行」に限定する"""

import datetime
import re
import unicodedata
from zoneinfo import ZoneInfo

DATE_HEADERS = ("架電日", "入力日")
DATE_PATTERN = re.compile(r"(?:(\d{4})[/年\-.])?(\d{1,2})[/月](\d{1,2})")


def _normalize(value):
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", value)).lower()


def _is_same_day(cell, day):
    """年が書かれていない場合は月日だけで比較する"""
    for year, month, date in DATE_PATTERN.findall(unicodedata.normalize("NFKC", cell)):
        if (int(month), int(date)) == (day.month, day.day) and (not year or int(year) == day.year):
            return True
    return False


def filter_by_date(records, rows, post_ts):
    """records のうち、投稿日の行に書かれている会社だけを返す"""
    day = datetime.datetime.fromtimestamp(float(post_ts), tz=ZoneInfo("Asia/Tokyo")).date()
    for header_index, header in enumerate(rows[:5]):
        for column, title in enumerate(header):
            if any(name in title for name in DATE_HEADERS):
                cells = {
                    _normalize(cell)
                    for row in rows[header_index + 1:]
                    if len(row) > column and _is_same_day(row[column], day)
                    for cell in row
                }
                # 処理によって企業名のキーが「会社名」「企業名」に分かれている
                return [r for r in records
                        if _normalize(r.get("会社名") or r.get("企業名") or "") in cells and (r.get("会社名") or r.get("企業名"))]
    print("  → 架電日の列が見つからないため、日付は照合しません")
    return records


def same_day(records, ss, post_ts, sheet_name="資料送付"):
    try:
        rows = ss.worksheet(sheet_name).get_all_values()
    except Exception as e:
        print(f"  → 日付確認用の読み込みに失敗したため、日付は照合しません: {e}")
        return records
    return filter_by_date(records, rows, post_ts)
