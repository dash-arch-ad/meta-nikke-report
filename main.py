import os
import json
import time
import calendar
import math
import re
import sys
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
import gspread
from google.oauth2.service_account import Credentials



# ==========================================
# 基本設定
# ==========================================

API_VERSION = "v27.0"
API_BASE = f"https://graph.facebook.com/{API_VERSION}"

SECRET_NAME = "APP_SECRET_JSON"
CONFIG_SHEET = "campaign_config"
CONFIG_HEADERS = ["name", "start_date", "end_date", "sheet_name", "enabled"]
UPDATE_GRACE_DAYS = 14

MEDIA_NAME = "Facebook広告"

# 標準ウェブサイト購入（Purchase）イベント
PURCHASE_ACTION_TYPES = {
    "offsite_conversion.fb_pixel_purchase"
}

ATTRIBUTION_WINDOWS = ["1d_view", "7d_click"]

HEADERS = [
    "media", "scope", "month", "day", "hour",
    "campaign_name", "adset_name", "ad_name",
    "audience", "cv_view_1d", "cv_click7d", "campaign_id",
]

SCOPE_ORDER = ["month", "day", "hour", "ad", "gender", "age", "pf"]

GENDER_LABELS = {"male": "男性", "female": "女性", "unknown": "不明"}
PLATFORM_LABELS = {
    "facebook": "Facebook",
    "instagram": "Instagram",
    "audience_network": "Audience Network",
    "threads": "Threads",
    "messenger": "Messenger",
    "uncategorized": "Uncategorized",
}

BREAKDOWNS = {
    "month": None,
    "day": None,
    "ad": None,
    "gender": "gender",
    "age": "age",
    "pf": "publisher_platform",
    "hour": "hourly_stats_aggregated_by_advertiser_time_zone",
}

# 日別のみ日単位。monthのみ月別、それ以外は配信期間全体。
DAILY_SCOPES = {"day"}

# API取得設定
REQUEST_TIMEOUT = 120
MAX_RETRIES = 5
PAGE_LIMIT = 500

session = requests.Session()


# ==========================================
# Secrets読み込み
# ==========================================

class ExportError(Exception):
    """Only fixed diagnostics and validated numbers may be displayed."""


def load_config():
    raw = os.environ.get(SECRET_NAME)

    if not raw:
        raise ExportError(
            f"GitHub Secretsの{SECRET_NAME}が設定されていません。"
        )

    try:
        config = json.loads(raw)
    except json.JSONDecodeError:
        raise ExportError(
            f"{SECRET_NAME}が正しいJSON形式ではありません。"
        ) from None

    try:
        meta = config["meta"]
        sheets = config["sheets"]
        service_account = config["gcp_service_account"]

        token = meta["token"]
        account_id = str(meta["account_id"]).strip()
        spreadsheet_id = sheets["spreadsheet_id"]

        if not isinstance(token, str) or not token.strip() or not account_id or not spreadsheet_id:
            raise ValueError("必須項目が空欄です。")

        if not service_account.get("client_email"):
            raise ValueError("client_emailがありません。")

        if not service_account.get("private_key"):
            raise ValueError("private_keyがありません。")

    except (AttributeError, KeyError, ValueError, TypeError):
        raise ExportError(
            "Secretsの設定項目が不足しています。"
        ) from None

    # JSON内で改行が\\nになっている場合に対応
    service_account["private_key"] = (
        service_account["private_key"].replace("\\n", "\n")
    )

    if account_id.startswith("act_"):
        account_id = account_id[4:]

    if not re.fullmatch(r"[0-9]+", account_id):
        raise ExportError("広告アカウントIDの形式が不正です。")

    return token, account_id, spreadsheet_id, service_account


# ==========================================
# Meta API通信
# ==========================================

def meta_get(url, token, params, report=print):
    headers = {"Authorization": f"Bearer {token}"}
    retry_statuses = {429, 500, 502, 503, 504}
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(
                url, headers=headers, params=params, timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        except (requests.Timeout, requests.ConnectionError):
            problem = "Meta API connection failed."
            retry = True
        except requests.RequestException:
            raise ExportError("Meta API request failed.") from None
        else:
            status = response.status_code
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if 200 <= status < 300 and isinstance(payload, dict) and "error" not in payload:
                return payload
            details = [f"HTTP {status}"]
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict):
                for key in ("code", "error_subcode"):
                    if type(error.get(key)) is int and 0 <= error[key] <= 2_147_483_647:
                        details.append(f"{key}={error[key]}")
            problem = "Meta API failed (" + ", ".join(details) + ")."
            retry = status in retry_statuses
        if not retry or attempt == MAX_RETRIES:
            raise ExportError(problem) from None
        wait = 2 ** attempt
        report('Meta API retry %s/%s (%ss)' % (attempt, MAX_RETRIES, wait,))
        time.sleep(wait)


def get_account_timezone(token, account_id, report=print):
    data = meta_get(f"{API_BASE}/act_{account_id}", token, {"fields": "timezone_name"}, report)
    timezone_name = data.get("timezone_name")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise ExportError("広告アカウントのタイムゾーンを取得できませんでした。")
    try:
        return ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise ExportError("広告アカウントのタイムゾーンが不正です。") from None


def next_cursor(endpoint, paging, params):
    if not isinstance(paging["next"], str):
        raise ExportError("Meta API returned invalid paging.")
    target = urlsplit(paging["next"])
    expected = urlsplit(endpoint)
    if (target.scheme, target.netloc, target.path) != (expected.scheme, expected.netloc, expected.path):
        raise ExportError("Meta API returned an unexpected paging destination.")
    query = parse_qs(target.query, keep_blank_values=True)
    if target.fragment or set(query) - (set(params) | {"after", "access_token"}):
        raise ExportError("Meta API returned unsupported paging.")
    cursors = paging.get("cursors", {})
    if not isinstance(cursors, dict):
        raise ExportError("Meta API returned invalid cursors.")
    candidates = query.get("after", [])
    if len(candidates) > 1:
        raise ExportError("Meta API returned ambiguous paging.")
    cursor = cursors.get("after", candidates[0] if candidates else None)
    if not isinstance(cursor, str) or not cursor or (candidates and candidates != [cursor]):
        raise ExportError("Meta API returned unsupported paging.")
    return cursor


def first_day_of_month(target):
    return target.replace(day=1)


def add_months(target, months):
    year = target.year + (target.month - 1 + months) // 12
    month = (target.month - 1 + months) % 12 + 1

    day = min(
        target.day,
        calendar.monthrange(year, month)[1],
    )

    return date(year, month, day)


def get_month_ranges(start, end):
    ranges = []
    current = first_day_of_month(start)

    while current <= end:
        month_end = add_months(current, 1) - timedelta(days=1)

        since = max(current, start)
        until = min(month_end, end)

        if since <= until:
            ranges.append((since, until))

        current = add_months(current, 1)

    return ranges


def sheet_range(title, cells):
    return "'" + title.replace("'", "''") + "'!" + cells


def config_date(value):
    try:
        if type(value) in (int, float) and value == int(value):
            return date(1899, 12, 30) + timedelta(days=int(value))
        if isinstance(value, str):
            return date.fromisoformat(value.strip().replace("/", "-"))
    except (ValueError, OverflowError):
        pass
    raise ExportError("campaign_config contains an invalid date.")


def read_campaign_config(spreadsheet):
    values = spreadsheet.values_get(sheet_range(CONFIG_SHEET, "A:E"), params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER",
    }).get("values", [])
    if not values or values[0] != CONFIG_HEADERS:
        raise ExportError("campaign_config header is invalid.")
    configs = []
    for raw in values[1:]:
        row = (raw + [""] * 5)[:5]
        name, start, end, title, enabled = row
        # Unused rows can contain unchecked checkboxes.
        if all(v == "" for v in row[:4]) and enabled in ("", False, "FALSE"):
            continue
        if enabled is True or enabled == "TRUE":
            active = True
        elif enabled is False or enabled == "FALSE":
            active = False
        else:
            raise ExportError("campaign_config contains an invalid enabled value.")
        if not isinstance(name, str) or not name.strip() or not isinstance(title, str):
            raise ExportError("campaign_config contains an invalid name or sheet name.")
        name, title = name.strip(), title.strip()
        if (not title or len(title) > 100 or title.casefold() == CONFIG_SHEET.casefold()
                or any(c in title for c in ":\\/?*[]") or any(ord(c) < 32 for c in title)):
            raise ExportError("campaign_config contains an invalid destination sheet.")
        start, end = config_date(start), config_date(end)
        if start > end:
            raise ExportError("campaign_config contains a reversed date range.")
        configs.append((name, start, end, title, active))
    return configs


def is_update_target(config, today):
    _, start, end, _, enabled = config
    return enabled and start < today and (today - end).days <= UPDATE_GRACE_DAYS


def list_campaigns(token, account_id, report=print):
    url = f"{API_BASE}/act_{account_id}/campaigns"
    params = {"fields": "id,name", "limit": PAGE_LIMIT}
    campaigns, seen = {}, set()
    while True:
        result = meta_get(url, token, params, report)
        if not isinstance(result.get("data"), list):
            raise ExportError("Meta API returned invalid campaigns.")
        for item in result["data"]:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not re.fullmatch(r"[0-9]+", item["id"])
                    or not isinstance(item.get("name"), str) or not item["name"]):
                raise ExportError("Meta API returned an invalid campaign.")
            if item["id"] in campaigns and campaigns[item["id"]] != item["name"]:
                raise ExportError("Meta API returned inconsistent campaign names.")
            campaigns[item["id"]] = item["name"]
        paging = result.get("paging", {})
        if not isinstance(paging, dict):
            raise ExportError("Meta API returned invalid paging.")
        if "next" not in paging:
            return campaigns
        cursor = next_cursor(url, paging, params)
        if cursor in seen or token in cursor:
            raise ExportError("Meta API returned an invalid or repeated cursor.")
        seen.add(cursor)
        params["after"] = cursor


def to_sheet_date(value):
    """
    Google Sheetsの日付シリアル値へ変換。
    RAWで書き込み、DATE書式を設定する。
    """
    if not value:
        return ""

    if isinstance(value, str):
        value = date.fromisoformat(value)

    origin = date(1899, 12, 30)
    return (value - origin).days


# ==========================================
# Insights取得
# ==========================================

def fetch_insights(
    token,
    account_id,
    campaign_id,
    scope,
    since,
    until,
    report=print,
):
    url = f"{API_BASE}/act_{account_id}/insights"

    level = "ad" if scope == "ad" else "campaign"
    dimension_fields = ["campaign_id", "campaign_name"]
    if scope == "ad":
        dimension_fields.extend(["adset_name", "ad_name"])

    params = {
        "level": level,
        "filtering": json.dumps([{"field": "campaign.id", "operator": "IN", "value": [campaign_id]}]),
        "fields": ",".join(["date_start", "date_stop", *dimension_fields, "actions"]),
        "time_range": json.dumps({
            "since": since.isoformat(),
            "until": until.isoformat(),
        }),
        "action_attribution_windows": json.dumps(
            ATTRIBUTION_WINDOWS
        ),
        "action_breakdowns": "action_type",
        "action_report_time": "impression",
        "limit": PAGE_LIMIT,
    }

    # 日別のみ1日ごと。それ以外はリクエスト期間全体。
    params["time_increment"] = (
        1 if scope in DAILY_SCOPES else "all_days"
    )

    breakdown = BREAKDOWNS[scope]

    if breakdown:
        params["breakdowns"] = breakdown

    all_data = []
    seen = set()
    while True:
        result = meta_get(url, token, params, report)
        if not isinstance(result.get("data"), list):
            raise ExportError("Meta API returned invalid data.")
        for item in result["data"]:
            validate_insight(item, breakdown, since, until, scope)
            if item.get("campaign_id") != campaign_id:
                raise ExportError("Meta API returned an unexpected campaign.")
        all_data.extend(result["data"])
        paging = result.get("paging", {})
        if not isinstance(paging, dict):
            raise ExportError("Meta API returned invalid paging.")
        if "next" not in paging:
            return all_data
        cursor = next_cursor(url, paging, params)
        if cursor in seen or token in cursor:
            raise ExportError("Meta API returned an invalid or repeated cursor.")
        seen.add(cursor)
        params["after"] = cursor


def validate_insight(item, breakdown, since, until, scope):
    if not isinstance(item, dict):
        raise ExportError("Meta API returned an invalid row.")
    keys = ["date_start", "campaign_name"]
    if scope == "ad":
        keys.extend(["adset_name", "ad_name"])
    if breakdown:
        keys.append(breakdown)
    if any(not isinstance(item.get(key), str) or not item[key] for key in keys):
        raise ExportError("Meta API returned an incomplete row.")
    text = item["date_start"]
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise ExportError("Meta API returned an invalid date.") from None
    if text != day.isoformat() or not since <= day <= until:
        raise ExportError("Meta API returned an out-of-range date.")
    actions = item.get("actions", [])
    if not isinstance(actions, list) or any(
        not isinstance(action, dict)
        or not isinstance(action.get("action_type"), str) or not action["action_type"]
        for action in actions
    ):
        raise ExportError("Meta API returned invalid actions.")


def extract_purchase_cv(actions, hourly=False):
    totals = dict.fromkeys(ATTRIBUTION_WINDOWS, 0.0)
    for action in actions:
        if action["action_type"] not in PURCHASE_ACTION_TYPES:
            continue
        for window in ATTRIBUTION_WINDOWS:
            if window not in action:
                continue
            raw = action[window]
            try:
                if type(raw) not in (str, int, float):
                    raise ValueError
                number = float(raw)
            except (ValueError, OverflowError):
                raise ExportError("Meta API returned an invalid purchase count.") from None
            totals[window] += number
            if not math.isfinite(totals[window]) or number < 0:
                raise ExportError("Meta API returned an invalid purchase count.")

    result = []
    for window in ATTRIBUTION_WINDOWS:
        number = totals[window]
        result.append(int(number) if number.is_integer() else number)
    return result


def build_row(scope, data):
    actual_date = date.fromisoformat(data["date_start"])
    month_value = to_sheet_date(first_day_of_month(actual_date)) if scope in {"month", "day"} else ""
    day_value = to_sheet_date(actual_date) if scope == "day" else ""
    audience = ""
    if scope == "gender":
        audience = GENDER_LABELS.get(data.get("gender"), "不明")
    elif scope == "age":
        audience = data["age"]
    elif scope == "pf":
        audience = PLATFORM_LABELS.get(data.get("publisher_platform"), "Uncategorized")
    cv_view_1d, cv_click7d = extract_purchase_cv(data.get("actions", []), hourly=(scope == "hour"))
    return [
        MEDIA_NAME, scope, month_value, day_value,
        data.get(BREAKDOWNS["hour"], "") if scope == "hour" else "",
        data["campaign_name"],
        data.get("adset_name", "") if scope == "ad" else "",
        data.get("ad_name", "") if scope == "ad" else "",
        audience, cv_view_1d, cv_click7d, data["campaign_id"],
    ]


def row_sort_key(row):
    return (SCOPE_ORDER.index(row[1]), row[2] if isinstance(row[2], int) else -1,
            row[3] if isinstance(row[3], int) else -1, *map(str, row[4:9]), row[11])


def collect_campaign(token, account_id, campaign_id, start, end, report=print):
    rows = []
    for scope in SCOPE_ORDER:
        report('取得開始 scope=%s' % scope)
        ranges = get_month_ranges(start, end) if scope == "month" else [(start, end)]
        for since, until in ranges:
            records = fetch_insights(token, account_id, campaign_id, scope, since, until, report)
            rows.extend(build_row(scope, record) for record in records)
    return rows


def collect_all_data(token, account_id, configs, today, report=print):
    targets = [c for c in configs if is_update_target(c, today)]
    if not targets:
        return {}
    campaigns = list_campaigns(token, account_id, report)
    # 同じ出力先・同じIDへの異なる期間設定は誤上書き防止のため拒否。
    jobs = {}
    for name, start, end, title, enabled in configs:
        for cid, campaign_name in campaigns.items():
            if name not in campaign_name:
                continue
            key = (title, cid)
            spec = (start, end, enabled)
            if key in jobs and jobs[key] != spec:
                if is_update_target((name, start, end, title, enabled), today) or is_update_target((name, *jobs[key][:2], title, jobs[key][2]), today):
                    raise ExportError("Conflicting campaign settings for the same destination.")
            else:
                jobs[key] = spec
    updates = {}
    cache = {}
    for (title, cid), (start, end, enabled) in jobs.items():
        if not is_update_target(("", start, end, title, enabled), today):
            continue
        until = min(end, today - timedelta(days=1))
        key = (cid, start, until)
        if key not in cache:
            cache[key] = collect_campaign(token, account_id, cid, start, until, report)
        rows = cache[key]
        if rows:
            updates.setdefault(title, {})[cid] = rows
        else:
            report("Campaign returned zero rows; existing data retained.")
    return updates


# ==========================================
# Google Sheets認証
# ==========================================

def connect_sheet(spreadsheet_id, service_account):
    credentials = Credentials.from_service_account_info(
        service_account,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    client = gspread.authorize(credentials)
    client.set_timeout((15, 210))
    return client.open_by_key(spreadsheet_id)


PUBLICATION_KEY = "meta_nikke_gitreport_publication"


def raw_cell(value):
    if value == "":
        return {}
    key = "stringValue" if isinstance(value, str) else "numberValue"
    return {"userEnteredValue": {key: value}}


def column_format(sheet_id, first, last, number_type, pattern):
    return {"repeatCell": {
        "range": {"sheetId": sheet_id, "startColumnIndex": first, "endColumnIndex": last},
        "cell": {"userEnteredFormat": {"numberFormat": {"type": number_type, "pattern": pattern}}},
        "fields": "userEnteredFormat.numberFormat",
    }}


def existing_report_rows(spreadsheet, title):
    values = spreadsheet.values_get(sheet_range(title, "A:L"), params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER",
    }).get("values", [])
    if not values:
        return []
    if values[0] != HEADERS:
        raise ExportError("Destination sheet has an incompatible header; existing data retained.")
    # Refuse formula cells in the owned report area to avoid replacing user formulas.
    formulas = spreadsheet.values_get(sheet_range(title, "A:L"), params={
        "valueRenderOption": "FORMULA",
    }).get("values", [])
    if any(isinstance(v, str) and v.startswith("=") for row in formulas for v in row):
        raise ExportError("Destination report contains formulas; existing data retained.")
    rows = []
    for row in values[1:]:
        if not row or all(v == "" for v in row):
            continue
        if (len(row) != len(HEADERS) or row[0] != MEDIA_NAME or row[1] not in SCOPE_ORDER
                or not isinstance(row[11], str) or not re.fullmatch(r"[0-9]+", row[11])):
            raise ExportError("Destination report contains incompatible data; existing data retained.")
        for i in (2, 3):
            if row[i] != "":
                if type(row[i]) not in (int, float) or row[i] != int(row[i]):
                    raise ExportError("Destination report contains an invalid date.")
                row[i] = int(row[i])
        rows.append(row)
    return rows


def write_to_sheet(spreadsheet, updates, report=print):
    if not updates:
        report("No report updates; existing data retained.")
        return
    # All output sheets, formats, notes and receipt are committed together.
    metadata = spreadsheet.fetch_sheet_metadata(params={"fields":
        "sheets(properties(sheetId,title,gridProperties)),developerMetadata(metadataId,metadataKey)"
    })
    properties = [sheet["properties"] for sheet in metadata["sheets"]]
    by_title = {p["title"]: p for p in properties}
    in_use = {p["sheetId"] for p in properties}
    commands = []
    total = 0
    for title, replacements in updates.items():
        sheet = by_title.get(title)
        if sheet is None and any(t.casefold() == title.casefold() for t in by_title):
            raise ExportError("Destination sheet name conflicts with an existing sheet.")
        old_rows = existing_report_rows(spreadsheet, title) if sheet is not None else []
        # Zero-row campaigns are absent from replacements and remain untouched.
        data_rows = [r for r in old_rows if r[11] not in replacements]
        for new_rows in replacements.values():
            data_rows.extend(new_rows)
        data_rows.sort(key=row_sort_key)
        rows = [HEADERS, *data_rows]
        height, width = max(len(rows), 2), len(HEADERS)
        total += len(data_rows)
        if sheet is None:
            sheet_id = 1
            while sheet_id in in_use:
                sheet_id += 1
            in_use.add(sheet_id)
            commands.append({"addSheet": {"properties": {
                "sheetId": sheet_id, "title": title,
                "gridProperties": {"rowCount": height, "columnCount": width, "frozenRowCount": 1},
            }}})
        else:
            sheet_id = sheet["sheetId"]
            grid = sheet["gridProperties"]
            for dimension, needed, current in (("ROWS", height, grid["rowCount"]),
                                                ("COLUMNS", width, grid["columnCount"])):
                if needed > current:
                    commands.append({"appendDimension": {
                        "sheetId": sheet_id, "dimension": dimension, "length": needed - current,
                    }})
            if grid.get("frozenRowCount", 0) != 1:
                commands.append({"updateSheetProperties": {
                    "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                    "fields": "gridProperties.frozenRowCount",
                }})
        commands.extend([
            {"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": width},
                "rows": [{"values": [raw_cell(v) for v in row]} for row in rows],
                "fields": "userEnteredValue",
            }},
            column_format(sheet_id, 2, 4, "DATE", "yyyy-mm-dd"),
            column_format(sheet_id, 9, 11, "NUMBER", "0.##"),
            column_format(sheet_id, 11, 12, "TEXT", "@"),
            {"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                          "startColumnIndex": 9, "endColumnIndex": 11},
                "cell": {"note": "website_purchase"}, "fields": "note",
            }},
        ])

    for item in metadata.get("developerMetadata", []):
        if item["metadataKey"] == PUBLICATION_KEY:
            commands.append({"deleteDeveloperMetadata": {
                "dataFilter": {"developerMetadataLookup": {"metadataId": item["metadataId"]}},
            }})
    receipt = uuid.uuid4().hex
    commands.append({"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": PUBLICATION_KEY, "metadataValue": receipt,
        "location": {"spreadsheet": True}, "visibility": "DOCUMENT",
    }}})
    try:
        spreadsheet.batch_update({"requests": commands})
    except Exception:
        try:
            state = spreadsheet.fetch_sheet_metadata(params={"fields": "developerMetadata(metadataKey,metadataValue)"})
        except Exception:
            raise ExportError("Google Sheetsの書き込み結果を確認できませんでした。") from None
        if not any(
            entry.get("metadataKey") == PUBLICATION_KEY and entry.get("metadataValue") == receipt
            for entry in state.get("developerMetadata", [])
        ):
            raise ExportError("Google Sheetsの書き込み完了を確認できませんでした。") from None
    report('出力完了 / %sシート / データ%s行' % (len(updates), total))


def main(report=print):
    report("Meta広告レポート処理開始")
    token, account_id, spreadsheet_id, service_account = load_config()
    spreadsheet = connect_sheet(spreadsheet_id, service_account)
    configs = read_campaign_config(spreadsheet)
    if not any(c[4] for c in configs):
        report("No enabled campaigns; existing data retained.")
        return
    timezone = get_account_timezone(token, account_id, report)
    today = datetime.now(timezone).date()
    updates = collect_all_data(token, account_id, configs, today, report)
    # API取得がすべて成功した場合に限り書き込む。
    write_to_sheet(spreadsheet, updates, report)
    report("すべての処理が正常に完了しました。")


def run_cli() -> int:
    # Only report() can reach Actions. Suppress dependency logs, wire dumps,
    # warnings and raw tracebacks, including direct writes to file descriptors.
    with os.fdopen(os.dup(2), "w", buffering=1) as diagnostics:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)

        def report(message: str) -> None:
            print(message, file=diagnostics, flush=True)

        try:
            main(report)
        except ExportError as error:
            report(str(error))
            return 1
        except Exception:
            report("Export failed. See the last operation above.")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(run_cli())
