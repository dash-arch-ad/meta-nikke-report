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
CONFIG_SHEET = "設定"
CONFIG_HEADERS = ["name", "media", "start_date", "end_date", "enabled", "level"]
CONFIG_MEDIA_SUFFIX = {"meta": "FB", "google": "G"}
UPDATE_GRACE_DAYS = 14

MEDIA_NAME = "FB"

# 標準ウェブサイト購入（Purchase）イベント
PURCHASE_ACTION_TYPES = {
    "offsite_conversion.fb_pixel_purchase"
}
CHECKOUT_ACTION_TYPE = "offsite_conversion.fb_pixel_initiate_checkout"

ATTRIBUTION_WINDOWS = ["1d_view", "7d_click"]

# Media-specific output schemas. IDs are used internally, not written to cells.
# Recognize previous Meta schema for a safe in-place migration.
META_PREVIOUS_HEADERS = [
    "media", "scope", "month", "day", "hour", "campaign_name",
    "adset_name", "ad_name", "audience", "cv_view_1d", "cv_click7d",
]
META_DELIVERY_HEADERS = [
    "media", "scope", "month", "day", "hour", "campaign_name",
    "adset_name", "ad_name", "audience", "spend_fee", "impressions", "clicks",
    "cv_view_1d", "cv_click7d", "video_views",
]
META_HEADERS = META_DELIVERY_HEADERS[:12] + ["m_cv"] + META_DELIVERY_HEADERS[12:]
GOOGLE_CONVERSION_ACTIONS = ("Store visits", "全店_問い合わせ")
# Previous Google-only schema, recognized for a safe in-place upgrade.
GOOGLE_PREVIOUS_HEADERS = [
    "media", "scope", "month", "day", "hour", "campaign_name",
    "adset_name", "keyword", "matchtype",
    "all_cv_CTAボタンクリック", "all_cv_体験申込完了",
    "spend_fee", "impressions", "clicks",
]
GOOGLE_VIDEO_HEADERS = [
    "media", "scope", "month", "day", "hour", "campaign_name",
    "adset_name", "audience", "keyword", "matchtype",
    "spend_fee", "impressions", "clicks",
    "all_cv_CTAボタンクリック", "all_cv_体験申込完了", "video_views",
]
GOOGLE_HEADERS = GOOGLE_VIDEO_HEADERS[:13] + ["m_cv", "cv_view", "cv_click", "video_views"]
GOOGLE_MATCH_TYPES = {"EXACT": "完全一致", "PHRASE": "フレーズ一致", "BROAD": "部分一致"}
LEGACY_HEADERS = META_PREVIOUS_HEADERS + [
    "all_cv_CTAボタンクリック", "all_cv_体験申込完了", "campaign_id",
]
META_SCOPES = ["month", "day", "hour", "ad", "gender", "age", "pf"]
GOOGLE_SCOPES = ["month", "day", "hour", "gender", "age", "keyword"]
SCOPE_ORDER = ["month", "day", "hour", "ad", "gender", "age", "pf", "keyword"]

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


def load_secret():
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

    if not isinstance(config, dict):
        raise ExportError("SecretsのJSON形式が不正です。")
    return config


def load_config(config):
    try:
        sheets = config["sheets"]
        service_account = config["gcp_service_account"]
        spreadsheet_id = sheets["spreadsheet_id"]

        if not isinstance(spreadsheet_id, str) or not spreadsheet_id.strip():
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

    return spreadsheet_id, service_account


def meta_config(config):
    try:
        meta = config["meta"]
        token = meta["token"]
        account_id = str(meta["account_id"]).strip()
        if not isinstance(token, str) or not token.strip() or not account_id:
            raise ValueError
    except (AttributeError, KeyError, ValueError, TypeError):
        raise ExportError("Meta Ads Secrets configuration is missing or invalid.") from None

    if account_id.startswith("act_"):
        account_id = account_id[4:]

    if not re.fullmatch(r"[0-9]+", account_id):
        raise ExportError("広告アカウントIDの形式が不正です。")

    return token, account_id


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
    raise ExportError("設定シート: contains an invalid date.")


def read_campaign_config(spreadsheet):
    values = spreadsheet.values_get(sheet_range(CONFIG_SHEET, "A:F"), params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER",
    }).get("values", [])
    if not values or values[0] != CONFIG_HEADERS:
        raise ExportError("設定シートのヘッダーが不正です。")
    configs = {"FB": [], "G": []}
    destinations = {}
    for raw in values[1:]:
        row = (raw + [""] * 6)[:6]
        name, media, start, end, enabled, level = row
        # Unused rows can contain unchecked checkboxes.
        if all(v == "" for v in row[:4]) and enabled in ("", False, "FALSE"):
            continue
        if enabled is True or enabled == "TRUE":
            active = True
        elif enabled is False or enabled == "FALSE":
            active = False
        else:
            raise ExportError("設定シート: contains an invalid enabled value.")
        if not isinstance(name, str) or not name.strip():
            raise ExportError("設定シート: contains an invalid name.")
        name = name.strip()
        suffix = CONFIG_MEDIA_SUFFIX.get(media.strip().casefold()) if isinstance(media, str) else None
        if suffix is None:
            raise ExportError("設定シート: media must be Meta or Google.")
        level = level.strip().lower() if isinstance(level, str) else None
        if level == "":
            level = "campaign"
        if level not in {"campaign", "adset"}:
            raise ExportError("設定シート: level must be campaign or adset.")
        start, end = config_date(start), config_date(end)
        if start > end:
            raise ExportError("設定シート: contains a reversed date range.")
        title = f"{name}_{start:%y%m}{suffix}"
        if (len(title) > 100 or title.casefold() == CONFIG_SHEET.casefold()
                or any(c in title for c in ":\\/?*[]") or any(ord(c) < 32 for c in title)):
            raise ExportError("設定シート: contains an invalid destination sheet.")
        spec = (name, start, end, title, active, level)
        if title.casefold() in destinations:
            if destinations[title.casefold()] != spec:
                raise ExportError("設定シート: conflicting rows generate the same destination sheet.")
            continue
        destinations[title.casefold()] = spec
        configs[suffix].append(spec)
    return configs


def is_update_target(config, today):
    _, start, end, _, enabled, *_ = config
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
    report_level="campaign",
    checkout_only=False,
):
    url = f"{API_BASE}/act_{account_id}/insights"

    level = "ad" if scope == "ad" else report_level
    if checkout_only and level == "campaign":
        level = "adset"
    dimension_fields = ["campaign_id", "campaign_name"]
    if level in {"adset", "ad"}:
        dimension_fields.extend(["adset_id", "adset_name"])
    if level == "ad":
        dimension_fields.extend(["ad_id", "ad_name"])

    metric_fields = ["actions", "spend", "impressions", "inline_link_clicks"]
    # Meta's Insights API does not permit video_* fields with hourly breakdowns.
    if scope != "hour":
        metric_fields.append("video_thruplay_watched_actions")
    if checkout_only:
        metric_fields = ["actions"]

    params = {
        "level": level,
        "filtering": json.dumps([{"field": "campaign.id", "operator": "IN", "value": [campaign_id]}]),
        "fields": ",".join(["date_start", "date_stop", *dimension_fields, *metric_fields]),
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

    if checkout_only:
        # Use the actual attribution setting configured at ad-set level.
        # Do not combine this with the explicit purchase attribution windows.
        del params["action_attribution_windows"]
        params["use_unified_attribution_setting"] = "true"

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
            validate_insight(item, breakdown, since, until, scope, level)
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


def validate_insight(item, breakdown, since, until, scope, level):
    if not isinstance(item, dict):
        raise ExportError("Meta API returned an invalid row.")
    keys = ["date_start", "campaign_name"]
    if level in {"adset", "ad"}:
        keys.extend(["adset_name", "adset_id"])
    if level == "ad":
        keys.extend(["ad_name", "ad_id"])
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


def normalize_hour(value):
    if type(value) is int and 0 <= value <= 23:
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"([01][0-9]|2[0-3]):00:00\s*-\s*([01][0-9]|2[0-3]):59:59", value)
        if match and match.group(1) == match.group(2):
            return int(match.group(1))
    raise ExportError("Invalid hourly report value.")


def extract_meta_delivery(data, scope):
    try:
        spend = decimal_metric(data.get("spend", 0))
        if spend < 0:
            raise ValueError
        fee = spend / 0.4
        if not math.isfinite(fee):
            raise ValueError
        fee = int(fee) if fee.is_integer() else fee
        impressions = integer_metric(data.get("impressions", 0))
        clicks = integer_metric(data.get("inline_link_clicks", 0))
        if scope == "hour":
            # Unsupported is not the same as zero actual views.
            video_views = ""
        else:
            stats = data.get("video_thruplay_watched_actions", [])
            if not isinstance(stats, list):
                raise ValueError
            video_views = 0
            seen = set()
            for stat in stats:
                if not isinstance(stat, dict):
                    raise ValueError
                action_type = stat.get("action_type")
                if not isinstance(action_type, str) or not action_type or action_type in seen:
                    raise ValueError
                seen.add(action_type)
                # Use the total value, not its attribution-window subdivisions.
                video_views += integer_metric(stat["value"])
        return fee, impressions, clicks, video_views
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        raise ExportError("Meta API returned invalid delivery metrics.") from None


def checkout_count(actions):
    total = 0.0
    for action in actions:
        if action["action_type"] != CHECKOUT_ACTION_TYPE:
            continue
        try:
            number = decimal_metric(action["value"])
            if number < 0:
                raise ValueError
            total += number
            if not math.isfinite(total):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ExportError("Meta API returned an invalid checkout count.") from None
    return total


def meta_report_identity(scope, data, report_level):
    # Identity follows output grain, using IDs rather than display names.
    # Each non-day call covers a single requested aggregate period.
    # Only daily reports need the row date as part of the join key.
    key = [data["campaign_id"]]
    if scope == "day":
        key.append(data["date_start"])
    if report_level == "adset" or scope == "ad":
        key.append(data["adset_id"])
    if scope == "ad":
        key.append(data["ad_id"])
    breakdown = BREAKDOWNS[scope]
    if breakdown:
        key.append(normalize_hour(data[breakdown]) if scope == "hour" else data[breakdown])
    return tuple(key)


def merge_meta_checkout(scope, records, checkout_records, report_level):
    checkout_totals, examples = {}, {}
    for item in checkout_records:
        key = meta_report_identity(scope, item, report_level)
        total = checkout_totals.get(key, 0.0) + checkout_count(item.get("actions", []))
        if not math.isfinite(total):
            raise ExportError("Meta API returned an invalid checkout total.")
        checkout_totals[key] = total
        examples[key] = item

    rows, base_keys = [], set()
    for item in records:
        key = meta_report_identity(scope, item, report_level)
        if key in base_keys:
            raise ExportError("Meta API returned duplicate report dimensions.")
        base_keys.add(key)
        value = checkout_totals.get(key, 0.0)
        rows.append(build_row(scope, item, report_level, int(value) if value.is_integer() else value))
    # In case the attribution request returns a checkout-only dimension, keep
    # that result without inventing delivery or purchase conversions.
    for key, value in checkout_totals.items():
        if key not in base_keys and value:
            item = {k: v for k, v in examples[key].items() if k not in {
                "actions", "spend", "impressions", "inline_link_clicks", "video_thruplay_watched_actions",
            }}
            rows.append(build_row(scope, item, report_level, int(value) if value.is_integer() else value))
    return rows


def build_row(scope, data, report_level="campaign", m_cv=0):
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
    fee, impressions, clicks, video_views = extract_meta_delivery(data, scope)
    return [
        MEDIA_NAME, scope, month_value, day_value,
        normalize_hour(data.get(BREAKDOWNS["hour"])) if scope == "hour" else "",
        data["campaign_name"],
        data.get("adset_name", "") if scope == "ad" or report_level == "adset" else "",
        data.get("ad_name", "") if scope == "ad" else "",
        audience, fee, impressions, clicks, m_cv, cv_view_1d, cv_click7d, video_views,
    ]


def row_sort_key(row):
    return (SCOPE_ORDER.index(row[1]), row[2] if isinstance(row[2], int) else -1,
            row[3] if isinstance(row[3], int) else -1, row[4] if isinstance(row[4], int) else -1, *map(str, row[5:9]), row[0])


def collect_campaign(token, account_id, campaign_id, start, end, report=print, report_level="campaign"):
    rows = []
    for scope in META_SCOPES:
        report('取得開始 scope=%s' % scope)
        ranges = get_month_ranges(start, end) if scope == "month" else [(start, end)]
        for since, until in ranges:
            records = fetch_insights(token, account_id, campaign_id, scope, since, until, report, report_level)
            checkout_records = fetch_insights(token, account_id, campaign_id, scope, since, until, report, report_level, checkout_only=True)
            rows.extend(merge_meta_checkout(scope, records, checkout_records, report_level))
    return rows


def collect_all_data(token, account_id, configs, today, report=print):
    targets = [c for c in configs if is_update_target(c, today)]
    if not targets:
        return {}
    campaigns = list_campaigns(token, account_id, report)
    jobs = {}
    names = {}
    for name, start, end, title, enabled, level in targets:
        for cid, campaign_name in campaigns.items():
            if name not in campaign_name:
                continue
            key = (title, campaign_name)
            if key in names and names[key] != cid:
                raise ExportError("Duplicate Meta campaign names in one destination; existing data retained.")
            names[key] = cid
            jobs[(title, cid)] = (start, end, level)
    updates, cache = {}, {}
    for (title, cid), (start, end, level) in jobs.items():
        until = min(end, today - timedelta(days=1))
        key = (cid, start, until, level)
        if key not in cache:
            cache[key] = collect_campaign(token, account_id, cid, start, until, report, level)
        rows = cache[key]
        if rows:
            updates.setdefault(title, {})[(MEDIA_NAME, cid)] = rows
        else:
            report("Campaign returned zero rows; existing data retained.")
    return updates


# ==========================================
# Google Ads API (REST / OAuth 2.0)
# ==========================================
GOOGLE_API_VERSION = "v26"
# Campaign-level channel, not the network on which the impression occurred.
# Do not restrict discovery to these known enum values.
GOOGLE_MEDIA = {
    "SEARCH": "Google検索",
    "DISPLAY": "Googleディスプレイ",
    "PERFORMANCE_MAX": "P-MAX",
    "DEMAND_GEN": "Googleデマジェン",
    "VIDEO": "YouTube",
    "SHOPPING": "Googleショッピング",
    "MULTI_CHANNEL": "Googleアプリ",
    "HOTEL": "Googleホテル",
    "SMART": "Googleスマート",
    "LOCAL": "Googleローカル",
    "LOCAL_SERVICES": "Googleローカルサービス",
    "TRAVEL": "Googleトラベル",
    "UNKNOWN": "Googleその他",
    "UNSPECIFIED": "Googleその他",
}
GOOGLE_OTHER_MEDIA = GOOGLE_MEDIA["UNKNOWN"]
# P-MAX has asset groups, not ad groups; Local Services does not support
# ad-group resources. For unknown (including future) channels, default to
# campaign reports rather than assuming an ad-group structure.
GOOGLE_CAMPAIGN_ONLY_MEDIA = {
    GOOGLE_MEDIA["PERFORMANCE_MAX"],
    GOOGLE_MEDIA["LOCAL_SERVICES"],
    GOOGLE_OTHER_MEDIA,
}
GOOGLE_GENDER = {"MALE": "男性", "FEMALE": "女性"}
GOOGLE_AGE = {"AGE_RANGE_18_24": "18_24", "AGE_RANGE_25_34": "25_34",
              "AGE_RANGE_35_44": "35_44", "AGE_RANGE_45_54": "45_54",
              "AGE_RANGE_55_64": "55_64", "AGE_RANGE_65_UP": "65_UP",
              "AGE_RANGE_UNDETERMINED": "UNDETERMINED"}
GOOGLE_NETWORK = {"SEARCH": "Google検索", "SEARCH_PARTNERS": "検索パートナー",
                  "CONTENT": "ディスプレイ", "YOUTUBE": "YouTube",
                  "YOUTUBE_SEARCH": "YouTube検索", "YOUTUBE_WATCH": "YouTube",
                  "DISCOVER": "Discover", "GMAIL": "Gmail", "MAPS": "Google Maps",
                  "MIXED": "Mixed", "UNKNOWN": "不明", "UNSPECIFIED": "不明"}


def google_config():
    try:
        cfg = json.loads(os.environ[SECRET_NAME])["google_ads"]
        if not isinstance(cfg, dict):
            raise ValueError
        for key in ("developer_token", "client_id", "client_secret", "refresh_token", "customer_id"):
            if not isinstance(cfg[key], str) or not cfg[key].strip():
                raise ValueError
        cfg = dict(cfg)
        for key in ("customer_id", "login_customer_id"):
            if key == "login_customer_id" and not cfg.get(key):
                cfg.pop(key, None)
                continue
            value = cfg[key].replace("-", "").strip()
            if not re.fullmatch(r"[0-9]{10}", value):
                raise ValueError
            cfg[key] = value
        return cfg
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ExportError("Google Ads Secrets configuration is missing or invalid.") from None


def google_post(url, *, headers=None, form=None, body=None, report=print):
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.post(url, headers=headers, data=form, json=body,
                                    timeout=REQUEST_TIMEOUT, allow_redirects=False)
        except (requests.Timeout, requests.ConnectionError):
            problem, retry = "Google API connection failed.", True
        except requests.RequestException:
            raise ExportError("Google API request failed.") from None
        else:
            status = response.status_code
            if 200 <= status < 300:
                try:
                    return response.json()
                except ValueError:
                    raise ExportError("Google API returned invalid JSON.") from None
            problem = "Google API failed (HTTP %d)." % status
            retry = status in {429, 500, 502, 503, 504}
        if not retry or attempt == MAX_RETRIES:
            raise ExportError(problem) from None
        report("Google API retry %d/%d" % (attempt, MAX_RETRIES))
        time.sleep(2 ** attempt)


class GoogleAdsREST:
    def __init__(self, cfg, report=print):
        self.cfg, self.report = cfg, report
        self.headers = {"developer-token": cfg["developer_token"]}
        if cfg.get("login_customer_id"):
            self.headers["login-customer-id"] = cfg["login_customer_id"]
        self.url = (f"https://googleads.googleapis.com/{GOOGLE_API_VERSION}/customers/"
                    f"{cfg['customer_id']}/googleAds:searchStream")
        self.refresh()

    def refresh(self):
        result = google_post("https://oauth2.googleapis.com/token", form={
            "client_id": self.cfg["client_id"], "client_secret": self.cfg["client_secret"],
            "refresh_token": self.cfg["refresh_token"], "grant_type": "refresh_token",
        }, report=self.report)
        token = result.get("access_token") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ExportError("Google OAuth returned an invalid token.")
        self.headers["Authorization"] = "Bearer " + token
        self.refresh_at = time.monotonic() + 3000

    def search(self, query):
        if time.monotonic() >= self.refresh_at:
            self.refresh()
        payload = google_post(self.url, headers=self.headers, body={"query": query}, report=self.report)
        if not isinstance(payload, list):
            raise ExportError("Google Ads API returned an invalid stream.")
        rows = []
        for chunk in payload:
            if not isinstance(chunk, dict) or "error" in chunk or not isinstance(chunk.get("results", []), list):
                raise ExportError("Google Ads API returned an invalid stream chunk.")
            for row in chunk.get("results", []):
                if not isinstance(row, dict):
                    raise ExportError("Google Ads API returned an invalid row.")
                rows.append(row)
        return rows

    def today(self):
        rows = self.search("SELECT customer.time_zone FROM customer")
        if len(rows) != 1:
            raise ExportError("Google Ads account timezone is unavailable.")
        try:
            return datetime.now(ZoneInfo(rows[0]["customer"]["timeZone"])).date()
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            raise ExportError("Google Ads account timezone is invalid.") from None

    def campaigns(self):
        rows = self.search("SELECT campaign.id, campaign.name, campaign.advertising_channel_type "
                           "FROM campaign")
        campaigns = {}
        for row in rows:
            c = row.get("campaign", {})
            cid, name, channel = c.get("id"), c.get("name"), c.get("advertisingChannelType")
            if (not isinstance(cid, str) or not re.fullmatch(r"[0-9]+", cid)
                    or not isinstance(name, str) or not name
                    or (channel is not None and not isinstance(channel, str))):
                raise ExportError("Google Ads API returned an invalid campaign.")
            # Protobuf may omit an unspecified channel. Preserve the campaign
            # and use the same fallback for a new enum not yet in our mapping.
            spec = (name, GOOGLE_MEDIA.get(channel, GOOGLE_OTHER_MEDIA))
            if cid in campaigns and campaigns[cid] != spec:
                raise ExportError("Google Ads API returned inconsistent campaigns.")
            campaigns[cid] = spec
        return campaigns


GOOGLE_DEFINITIONS = {
    "month": ("campaign", "segments.month"),
    "day": ("campaign", "segments.date"),
    "hour": ("campaign", "segments.hour"),
    "gender": ("gender_view", "ad_group_criterion.gender.type"),
    "age": ("age_range_view", "ad_group_criterion.age_range.type"),
    "keyword": ("keyword_view", "ad_group.id, ad_group.name, ad_group_criterion.criterion_id, "
                "ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type"),
}


def integer_metric(value):
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        result = int(value)
    else:
        raise ValueError
    if result < 0:
        raise ValueError
    return result


def decimal_metric(value):
    if type(value) not in (int, float, str):
        raise ValueError
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def subtract_view_through(all_cv, view_cv):
    # Preserve fractional attribution credits, and do not hide a negative result.
    result = decimal_metric(all_cv) - decimal_metric(view_cv)
    if not math.isfinite(result):
        raise ExportError("Google Ads conversion difference is invalid.")
    return int(result) if result.is_integer() else result


def valid_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError
    return value


def google_dimensions(item, cid, media, scope, start, end, report_level="campaign"):
    c, seg = item["campaign"], item.get("segments", {})
    if c["id"] != cid or not isinstance(c["name"], str) or not c["name"]:
        raise ValueError
    month = day = hour = group = keyword = matchtype = audience = ""
    identity = ()
    if report_level == "adset" and scope != "keyword":
        ag = item["adGroup"]
        group = ag["name"]
        if not isinstance(group, str) or not group:
            raise ValueError
        identity = (valid_id(ag["id"]),)
    if scope in {"month", "day"}:
        d = date.fromisoformat(seg["month" if scope == "month" else "date"])
        if scope == "day" and not start <= d <= end:
            raise ValueError
        if scope == "month" and not first_day_of_month(start) <= d <= first_day_of_month(end):
            raise ValueError
        month = to_sheet_date(first_day_of_month(d))
        if scope == "day":
            day = to_sheet_date(d)
    elif scope == "hour":
        # Protobuf JSON may omit a default-valued hour (midnight).
        hour = seg.get("hour", 0)
        if type(hour) is not int or not 0 <= hour <= 23:
            raise ValueError
    elif scope == "keyword":
        ag, criterion = item["adGroup"], item["adGroupCriterion"]
        group = ag["name"]
        keyword = criterion["keyword"]["text"]
        matchtype = GOOGLE_MATCH_TYPES.get(criterion["keyword"]["matchType"], "不明")
        if not all(isinstance(x, str) and x for x in (group, keyword, matchtype)):
            raise ValueError
        identity = (valid_id(ag["id"]), valid_id(criterion["criterionId"]))
    elif scope == "gender":
        audience = GOOGLE_GENDER.get(item["adGroupCriterion"]["gender"]["type"], "不明")
    elif scope == "age":
        audience = GOOGLE_AGE.get(item["adGroupCriterion"]["ageRange"]["type"], "UNDETERMINED")
    dims = {
        "media": media, "scope": scope, "month": month, "day": day, "hour": hour,
        "campaign_name": c["name"], "adset_name": group, "keyword": keyword,
        "matchtype": matchtype, "audience": audience,
    }
    return (identity, tuple(dims[name] for name in GOOGLE_HEADERS if name in dims))


def google_campaign_rows(api, cid, media, start, end, report=print, report_level="campaign"):
    rows = []
    campaign_only = media in GOOGLE_CAMPAIGN_ONLY_MEDIA
    if campaign_only:
        if report_level == "adset":
            report("Google Ads campaign-level reporting used for this channel.")
        report_level = "campaign"
    for scope in GOOGLE_SCOPES:
        # These demographic/keyword resources are based on standard ad groups.
        # Do not fabricate rows for unsupported dimensions.
        if campaign_only and scope not in {"month", "day", "hour"}:
            continue
        if scope == "keyword" and media != GOOGLE_MEDIA["SEARCH"]:
            continue
        report("Google Ads acquisition scope=%s" % scope)
        resource, fields = GOOGLE_DEFINITIONS[scope]
        if report_level == "adset" and scope != "keyword":
            # Date/hour reports use ad_group; demographic views already have
            # ad-group granularity and expose ad_group attributes.
            if resource == "campaign":
                resource = "ad_group"
            fields += ", ad_group.id, ad_group.name"
        prefix = f"SELECT campaign.id, campaign.name, {fields}, "
        suffix = (f" FROM {resource} WHERE campaign.id = {cid} "
                  f"AND segments.date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'")
        if media == GOOGLE_MEDIA["PERFORMANCE_MAX"]:
            # Google's P-MAX reporting guide specifies the channel condition
            # for its campaign-level queries. Discovery still covers ALL types.
            suffix += " AND campaign.advertising_channel_type = 'PERFORMANCE_MAX'"
        if scope == "keyword":
            suffix += " AND ad_group_criterion.negative = FALSE"
        # Conversion segments and delivery metrics must be queried separately.
        delivery_query = prefix + "metrics.cost_micros, metrics.impressions, metrics.clicks, metrics.video_trueview_views" + suffix
        cv_query = prefix + "segments.conversion_action_name, metrics.all_conversions, metrics.view_through_conversions" + suffix
        grouped = {}
        for query, is_cv in ((delivery_query, False), (cv_query, True)):
            for item in api.search(query):
                try:
                    key = google_dimensions(item, cid, media, scope, start, end, report_level)
                    metrics = item.get("metrics", {})
                    if not isinstance(metrics, dict):
                        raise ValueError
                    totals = grouped.setdefault(key, [0.0, 0.0, 0, 0, 0, 0, 0])
                    if is_cv:
                        action = item.get("segments", {}).get("conversionActionName")
                        if not isinstance(action, str) or not action:
                            raise ValueError
                        count = decimal_metric(metrics.get("allConversions", 0))
                        if action in GOOGLE_CONVERSION_ACTIONS:
                            index = GOOGLE_CONVERSION_ACTIONS.index(action)
                            totals[index] += count
                            if not math.isfinite(totals[index]):
                                raise ValueError
                            if index == 1:
                                totals[6] += integer_metric(metrics.get("viewThroughConversions", 0))
                    else:
                        for i, field in enumerate(("costMicros", "impressions", "clicks", "videoTrueviewViews"), 2):
                            totals[i] += integer_metric(metrics.get(field, 0))
                except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                    raise ExportError("Google Ads API returned invalid report data.") from None
        for (_, dimensions), totals in grouped.items():
            if not any(totals):
                continue
            cv1, cv2, cost_micros, impressions, clicks, video_views, cv_view = totals
            fee = cost_micros / 1_000_000 / 0.4
            cv1, cv2, fee = (int(x) if x.is_integer() else x for x in (cv1, cv2, fee))
            # Non-view-through all conversions; engaged-view conversions may remain.
            cv_click = subtract_view_through(cv2, cv_view)
            rows.append([*dimensions, fee, impressions, clicks, cv1, cv_view, cv_click, video_views])
    return rows


def collect_google_data(api, configs, today, report=print):
    targets = [c for c in configs if is_update_target(c, today)]
    if not targets:
        return {}
    campaigns = api.campaigns()
    jobs, names = {}, {}
    for name, start, end, title, enabled, level in targets:
        for cid, (campaign_name, media) in campaigns.items():
            if name not in campaign_name:
                continue
            key = (title, media, campaign_name)
            if key in names and names[key] != cid:
                raise ExportError("Duplicate Google campaign names in one destination; existing data retained.")
            names[key] = cid
            jobs[(title, media, cid)] = (start, end, level)
    updates, cache = {}, {}
    for (title, media, cid), (start, end, level) in jobs.items():
        until = min(end, today - timedelta(days=1))
        key = (media, cid, start, until, level)
        if key not in cache:
            cache[key] = google_campaign_rows(api, cid, media, start, until, report, level)
        if cache[key]:
            updates.setdefault(title, {})[(media, cid)] = cache[key]
        else:
            report("Google campaign returned zero rows; existing data retained.")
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
IDENTITY_KEY = "gitreport_campaign_identity_v1"
GOOGLE_CV_CLICK_KEY = "gitreport_google_cv_click_definition"
GOOGLE_CV_CLICK_VERSION = "all_minus_view_v1"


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


def report_key(row):
    media = MEDIA_NAME if row[0] in {MEDIA_NAME, "Facebook広告"} else row[0]
    return (media, row[5])


def destination_media(title):
    if title.endswith("FB"):
        return {MEDIA_NAME, "Facebook広告"}
    if title.endswith("G"):
        return set(GOOGLE_MEDIA.values())
    raise ExportError("Destination sheet has an invalid media suffix.")


def destination_headers(title):
    return META_HEADERS if title.endswith("FB") else GOOGLE_HEADERS


def destination_scopes(title):
    return META_SCOPES if title.endswith("FB") else GOOGLE_SCOPES


def existing_report_rows(spreadsheet, title, grid_width, google_click_migrated=False):
    headers = destination_headers(title)
    max_width = max(len(headers), len(LEGACY_HEADERS))
    owned_range = "A:" + chr(64 + min(grid_width, max_width))
    values = spreadsheet.values_get(sheet_range(title, owned_range), params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER",
    }).get("values", [])
    if not values:
        return [], 0
    old_header = values[0]
    legacy = 0
    previous_google = title.endswith("G") and old_header in (GOOGLE_PREVIOUS_HEADERS, GOOGLE_VIDEO_HEADERS)
    previous_meta = title.endswith("FB") and old_header in (META_PREVIOUS_HEADERS, META_DELIVERY_HEADERS)
    if old_header != headers:
        legacy = (
            len(old_header) if previous_google or previous_meta else
            14 if old_header == LEGACY_HEADERS else
            13 if old_header == META_PREVIOUS_HEADERS + ["CV", "campaign_id"] else
            12 if old_header == META_PREVIOUS_HEADERS + ["campaign_id"] else 0
        )
        if not legacy:
            raise ExportError("Destination sheet has an incompatible header; existing data retained.")
    formulas = spreadsheet.values_get(sheet_range(title, owned_range), params={
        "valueRenderOption": "FORMULA",
    }).get("values", [])
    if any(isinstance(v, str) and v.startswith("=") for row in formulas for v in row):
        raise ExportError("Destination report contains formulas; existing data retained.")

    rows = []
    input_width = legacy or len(headers)
    for raw in values[1:]:
        if not raw or all(v == "" for v in raw):
            continue
        if len(raw) > input_width:
            raise ExportError("Destination report contains data outside its report columns.")
        row = list(raw) + [""] * (input_width - len(raw))
        if (row[0] not in destination_media(title) or not isinstance(row[5], str) or not row[5]
                or row[1] not in (META_SCOPES if legacy and not previous_google else destination_scopes(title))):
            raise ExportError("Destination report contains incompatible data; existing data retained.")
        old_id = None
        if previous_google:
            # Preserve existing Google-only metrics in their new columns.
            old_values = dict(zip(old_header, row))
            old_values["matchtype"] = GOOGLE_MATCH_TYPES.get(old_values["matchtype"], old_values["matchtype"])
            old_values["m_cv"] = old_values.get("all_cv_CTAボタンクリック", "")
            # Older schemas lack the view-through value; a true difference is unknown.
            old_values["cv_click"] = ""
            # Uncollected historical fields, such as view-through CV, remain blank.
            row = [old_values.get(h, "") for h in GOOGLE_HEADERS]
        elif previous_meta:
            # New metrics were not previously collected; keep unknown history blank.
            old_values = dict(zip(old_header, row))
            row = [old_values.get(h, "") for h in META_HEADERS]
        elif legacy:
            old_id = row[-1]
            if not isinstance(old_id, str) or not re.fullmatch(r"[0-9]+", old_id):
                raise ExportError("Destination legacy report contains an invalid campaign ID.")
            if title.endswith("FB"):
                old_values = dict(zip(old_header, row))
                row = [old_values.get(h, "") for h in META_HEADERS]
            else:
                # Preserve the older audience and conversion values; no invented delivery metrics.
                if row[1] not in GOOGLE_SCOPES:
                    continue
                old_values = dict(zip(old_header, row))
                old_values["m_cv"] = old_values.get("all_cv_CTAボタンクリック", "")
                old_values["cv_click"] = ""
                row = [old_values.get(h, "") for h in GOOGLE_HEADERS]
        elif title.endswith("G") and not google_click_migrated:
            # The immediately preceding schema had identical headers but used all CV.
            # Migrate retained rows once; missing history stays blank.
            view_index = GOOGLE_HEADERS.index("cv_view")
            click_index = GOOGLE_HEADERS.index("cv_click")
            if row[view_index] == "" or row[click_index] == "":
                row[click_index] = ""
            else:
                try:
                    row[click_index] = subtract_view_through(row[click_index], row[view_index])
                except (TypeError, ValueError, OverflowError):
                    raise ExportError("Existing Google conversion values are invalid.") from None
        for i in (2, 3):
            if row[i] != "":
                if type(row[i]) not in (int, float) or row[i] != int(row[i]):
                    raise ExportError("Destination report contains an invalid date.")
                row[i] = int(row[i])
        if len(row) != len(headers):
            raise ExportError("Destination report has an invalid output width.")
        rows.append((row, old_id))
    return rows, legacy


def campaign_identity_map(entries, title):
    result = {}
    for entry in entries:
        if entry.get("metadataKey") != IDENTITY_KEY:
            continue
        try:
            media, name, cid = json.loads(entry["metadataValue"])
            if media not in destination_media(title) or not isinstance(name, str) or not name:
                raise ValueError
            valid_id(cid)
            key = (MEDIA_NAME if media == "Facebook広告" else media, name)
            if key in result and result[key] != cid:
                raise ValueError
            result[key] = cid
        except (KeyError, TypeError, ValueError):
            raise ExportError("Destination campaign identity metadata is invalid.") from None
    return result


def write_to_sheet(spreadsheet, updates, report=print):
    if not updates:
        report("No report updates; existing data retained.")
        return
    # All output sheets, formats, notes and receipt are committed together.
    metadata = spreadsheet.fetch_sheet_metadata(params={"fields":
        "sheets(properties(sheetId,title,gridProperties),developerMetadata(metadataId,metadataKey,metadataValue)),"
        "developerMetadata(metadataId,metadataKey)"
    })
    properties = [sheet["properties"] for sheet in metadata["sheets"]]
    sheet_metadata = {item["properties"]["title"]: item.get("developerMetadata", []) for item in metadata["sheets"]}
    by_title = {p["title"]: p for p in properties}
    in_use = {p["sheetId"] for p in properties}
    commands = []
    total = 0
    for title, replacements in updates.items():
        sheet = by_title.get(title)
        if sheet is None and any(t.casefold() == title.casefold() for t in by_title):
            raise ExportError("Destination sheet name conflicts with an existing sheet.")
        headers = destination_headers(title)
        identity_entries = sheet_metadata.get(title, [])
        click_migrated = any(
            e.get("metadataKey") == GOOGLE_CV_CLICK_KEY and e.get("metadataValue") == GOOGLE_CV_CLICK_VERSION
            for e in identity_entries
        )
        old_rows, legacy = existing_report_rows(
            spreadsheet, title, sheet["gridProperties"]["columnCount"], click_migrated
        ) if sheet is not None else ([], 0)
        # Campaign IDs stay internal (sheet-level developer metadata, not cells).
        # This permits safe replacement even when a campaign is renamed.
        old_identities = campaign_identity_map(identity_entries, title)
        replacement_names = {}
        for key, new_rows in replacements.items():
            for row in new_rows:
                if len(row) != len(headers) or row[0] not in destination_media(title) or row[1] not in destination_scopes(title):
                    raise ExportError("Report media or schema does not match destination sheet.")
                name_key = report_key(row)
                if name_key in replacement_names and replacement_names[name_key] != key:
                    raise ExportError("Duplicate campaign name in destination; existing data retained.")
                replacement_names[name_key] = key
        data_rows = []
        next_identities = {}
        for row, old_id in old_rows:
            name_key = report_key(row)
            old_id = old_id if old_id is not None else old_identities.get(name_key)
            if old_id is not None and (name_key[0], old_id) in replacements:
                continue
            if old_id is None and name_key in replacement_names:
                # Manually pasted data without internal metadata falls back to name.
                continue
            if name_key in replacement_names:
                raise ExportError("Campaign name conflict with retained data; existing data retained.")
            if old_id is not None:
                if name_key in next_identities and next_identities[name_key] != old_id:
                    raise ExportError("Duplicate campaign names in retained data; existing data retained.")
                next_identities[name_key] = old_id
            data_rows.append(row)
        for new_rows in replacements.values():
            data_rows.extend(new_rows)
        for name_key, (_, cid) in replacement_names.items():
            next_identities[name_key] = cid
        for row in data_rows:
            if row[1] == "hour":
                row[4] = normalize_hour(row[4])
        data_rows.sort(key=row_sort_key)
        rows = [headers, *data_rows]
        height, width = max(len(rows), 2), len(headers)
        # Delete old report cells (including legacy trailing columns) only
        # within the previously verified report width, never adjacent data.
        clear_width = max(width, legacy)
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
        for entry in identity_entries:
            if entry.get("metadataKey") == IDENTITY_KEY:
                commands.append({"deleteDeveloperMetadata": {
                    "dataFilter": {"developerMetadataLookup": {"metadataId": entry["metadataId"]}},
                }})
        for (media, name), cid in next_identities.items():
            commands.append({"createDeveloperMetadata": {"developerMetadata": {
                "metadataKey": IDENTITY_KEY,
                "metadataValue": json.dumps([media, name, cid], ensure_ascii=False, separators=(",", ":")),
                "location": {"sheetId": sheet_id}, "visibility": "DOCUMENT",
            }}})
        if title.endswith("G") and not click_migrated:
            # Commit the definition marker and report cells in the same atomic write.
            for entry in identity_entries:
                if entry.get("metadataKey") == GOOGLE_CV_CLICK_KEY:
                    commands.append({"deleteDeveloperMetadata": {
                        "dataFilter": {"developerMetadataLookup": {"metadataId": entry["metadataId"]}},
                    }})
            commands.append({"createDeveloperMetadata": {"developerMetadata": {
                "metadataKey": GOOGLE_CV_CLICK_KEY,
                "metadataValue": GOOGLE_CV_CLICK_VERSION,
                "location": {"sheetId": sheet_id}, "visibility": "DOCUMENT",
            }}})
        if legacy:
            # Reset previous report formats and notes for columns being repurposed.
            commands.append({"repeatCell": {
                "range": {"sheetId": sheet_id, "startColumnIndex": 7, "endColumnIndex": clear_width},
                "cell": {}, "fields": "userEnteredFormat.numberFormat,note",
            }})
        commands.extend([
            {"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": clear_width},
                "rows": [{"values": [raw_cell(v) for v in row]} for row in rows],
                "fields": "userEnteredValue",
            }},
            column_format(sheet_id, 2, 4, "DATE", "yyyy-mm-dd"),
        ])
        if title.endswith("FB"):
            notes = {
                "m_cv": "website_checkouts_initiated",
                "cv_view_1d": "website_purchase",
                "cv_click7d": "website_purchase",
                "video_views": "ThruPlay（15秒以上、または短い動画の完了視聴）。hourはAPI制限により取得対象外。",
            }
        else:
            notes = {
                "m_cv": "CTAボタンクリック",
                "cv_view": "体験申込完了（ビュースルーコンバージョン）",
                "cv_click": "体験申込完了",
                "video_views": "TrueView視聴回数（Google Ads API）",
            }
        for field, note in notes.items():
            index = headers.index(field)
            commands.append({"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                          "startColumnIndex": index, "endColumnIndex": index + 1},
                "cell": {"note": note}, "fields": "note",
            }})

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
    report("Meta / Google Ads report start")
    secret = load_secret()
    spreadsheet_id, service_account = load_config(secret)
    spreadsheet = connect_sheet(spreadsheet_id, service_account)
    configs = read_campaign_config(spreadsheet)
    meta_configs, google_configs = configs["FB"], configs["G"]
    if not any(c[4] for c in meta_configs + google_configs):
        report("No enabled campaigns; existing data retained.")
        return

    updates = {}
    # 対象媒体の設定行だけを各広告APIへ渡す。
    if any(c[4] for c in meta_configs):
        token, account_id = meta_config(secret)
        timezone = get_account_timezone(token, account_id, report)
        today = datetime.now(timezone).date()
        updates.update(collect_all_data(token, account_id, meta_configs, today, report))

    if any(c[4] for c in google_configs):
        google = GoogleAdsREST(google_config(), report)
        google_updates = collect_google_data(google, google_configs, google.today(), report)
        updates.update(google_updates)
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
