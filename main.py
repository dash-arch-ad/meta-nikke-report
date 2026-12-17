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
CONFIG_HEADERS = ["name", "start_date", "end_date", "sheet_name", "enabled"]
UPDATE_GRACE_DAYS = 14

MEDIA_NAME = "FB"

# 標準ウェブサイト購入（Purchase）イベント
PURCHASE_ACTION_TYPES = {
    "offsite_conversion.fb_pixel_purchase"
}

ATTRIBUTION_WINDOWS = ["1d_view", "7d_click"]

HEADERS = [
    "media", "scope", "month", "day", "hour",
    "campaign_name", "adset_name", "ad_name",
    "audience", "cv_view_1d", "cv_click7d",
    "all_cv_CTAボタンクリック", "all_cv_体験申込完了", "campaign_id",
]

GOOGLE_CONVERSION_ACTIONS = ("CTAボタンクリック", "体験申込完了")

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
    raise ExportError("設定シート: contains an invalid date.")


def read_campaign_config(spreadsheet):
    values = spreadsheet.values_get(sheet_range(CONFIG_SHEET, "A:E"), params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER",
    }).get("values", [])
    if not values or values[0] != CONFIG_HEADERS:
        raise ExportError("設定シートのヘッダーが不正です。")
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
            raise ExportError("設定シート: contains an invalid enabled value.")
        if not isinstance(name, str) or not name.strip() or not isinstance(title, str):
            raise ExportError("設定シート: contains an invalid name or sheet name.")
        name, title = name.strip(), title.strip()
        if (not title or len(title) > 100 or title.casefold() == CONFIG_SHEET.casefold()
                or any(c in title for c in ":\\/?*[]") or any(ord(c) < 32 for c in title)):
            raise ExportError("設定シート: contains an invalid destination sheet.")
        start, end = config_date(start), config_date(end)
        if start > end:
            raise ExportError("設定シート: contains a reversed date range.")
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


def normalize_hour(value):
    if type(value) is int and 0 <= value <= 23:
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"([01][0-9]|2[0-3]):00:00\s*-\s*([01][0-9]|2[0-3]):59:59", value)
        if match and match.group(1) == match.group(2):
            return int(match.group(1))
    raise ExportError("Invalid hourly report value.")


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
        normalize_hour(data.get(BREAKDOWNS["hour"])) if scope == "hour" else "",
        data["campaign_name"],
        data.get("adset_name", "") if scope == "ad" else "",
        data.get("ad_name", "") if scope == "ad" else "",
        audience, cv_view_1d, cv_click7d, "", "", data["campaign_id"],
    ]


def row_sort_key(row):
    return (SCOPE_ORDER.index(row[1]), row[2] if isinstance(row[2], int) else -1,
            row[3] if isinstance(row[3], int) else -1, row[4] if isinstance(row[4], int) else -1, *map(str, row[5:9]), row[0], row[13])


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
            updates.setdefault(title, {})[(MEDIA_NAME, cid)] = rows
        else:
            report("Campaign returned zero rows; existing data retained.")
    return updates


# ==========================================
# Google Ads API (REST / OAuth 2.0)
# ==========================================
GOOGLE_API_VERSION = "v26"
GOOGLE_MEDIA = {"SEARCH": "Google検索", "DEMAND_GEN": "Googleデマジェン"}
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
                           "FROM campaign WHERE campaign.advertising_channel_type IN ('SEARCH','DEMAND_GEN')")
        campaigns = {}
        for row in rows:
            c = row.get("campaign", {})
            cid, name, channel = c.get("id"), c.get("name"), c.get("advertisingChannelType")
            if not isinstance(cid, str) or not re.fullmatch(r"[0-9]+", cid) or not isinstance(name, str) or not name or channel not in GOOGLE_MEDIA:
                raise ExportError("Google Ads API returned an invalid campaign.")
            spec = (name, GOOGLE_MEDIA[channel])
            if cid in campaigns and campaigns[cid] != spec:
                raise ExportError("Google Ads API returned inconsistent campaigns.")
            campaigns[cid] = spec
        return campaigns


def google_campaign_rows(api, cid, media, start, end, report=print):
    definitions = {
        "month": ("campaign", "segments.month"),
        "day": ("campaign", "segments.date"),
        "hour": ("campaign", "segments.hour"),
        "ad": ("ad_group_ad", "ad_group.id, ad_group.name, ad_group_ad.ad.id, ad_group_ad.ad.name"),
        "gender": ("gender_view", "ad_group_criterion.gender.type"),
        "age": ("age_range_view", "ad_group_criterion.age_range.type"),
        "pf": ("campaign", "segments.ad_network_type"),
    }
    rows = []
    for scope in SCOPE_ORDER:
        report("Google Ads acquisition scope=%s" % scope)
        resource, fields = definitions[scope]
        query = (f"SELECT campaign.id, campaign.name, {fields}, segments.conversion_action_name, metrics.all_conversions FROM {resource} "
                 f"WHERE campaign.id = {cid} AND segments.date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'")
        grouped = {}
        for item in api.search(query):
            c = item.get("campaign", {})
            if c.get("id") != cid or not isinstance(c.get("name"), str) or not c["name"]:
                raise ExportError("Google Ads API returned an unexpected campaign.")
            seg = item.get("segments", {})
            month = day = hour = group = ad = audience = ""
            identity = ()
            try:
                if scope in {"month", "day"}:
                    d = date.fromisoformat(seg[scope if scope == "month" else "date"])
                    if scope == "day" and not start <= d <= end or scope == "month" and not first_day_of_month(start) <= d <= first_day_of_month(end):
                        raise ValueError
                    month = to_sheet_date(first_day_of_month(d))
                    if scope == "day":
                        day = to_sheet_date(d)
                elif scope == "hour":
                    h = seg.get("hour", 0)
                    if type(h) is not int or not 0 <= h <= 23:
                        raise ValueError
                    hour = h
                elif scope == "ad":
                    ag, a = item["adGroup"], item["adGroupAd"]["ad"]
                    group, ad = ag["name"], a.get("name") or a["id"]
                    identity = (ag["id"], a["id"])
                elif scope == "gender":
                    audience = GOOGLE_GENDER.get(item["adGroupCriterion"]["gender"]["type"], "不明")
                elif scope == "age":
                    audience = GOOGLE_AGE.get(item["adGroupCriterion"]["ageRange"]["type"], "UNDETERMINED")
                elif scope == "pf":
                    network = seg.get("adNetworkType", "UNKNOWN")
                    audience = GOOGLE_NETWORK.get(network, network)
                action_name = seg.get("conversionActionName")
                if not isinstance(action_name, str) or not action_name:
                    raise ValueError
                raw = item.get("metrics", {}).get("allConversions", 0)
                if type(raw) not in (int, float, str):
                    raise ValueError
                cv = float(raw)
                if not math.isfinite(cv):
                    raise ValueError
            except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                raise ExportError("Google Ads API returned invalid report data.") from None
            key = (media, scope, month, day, hour, c["name"], group, ad, audience)
            key_id = (key, identity)
            totals = grouped.setdefault(key_id, [0.0] * len(GOOGLE_CONVERSION_ACTIONS))
            if action_name in GOOGLE_CONVERSION_ACTIONS:
                index = GOOGLE_CONVERSION_ACTIONS.index(action_name)
                totals[index] += cv
                if not math.isfinite(totals[index]):
                    raise ExportError("Google Ads conversion total is invalid.")
        for (key, _), totals in grouped.items():
            values = [int(cv) if cv.is_integer() else cv for cv in totals]
            rows.append([*key, "", "", *values, cid])
    return rows


def collect_google_data(api, configs, today, report=print):
    if not any(is_update_target(c, today) for c in configs):
        return {}
    campaigns = api.campaigns()
    jobs = {}
    for name, start, end, title, enabled in configs:
        for cid, (campaign_name, media) in campaigns.items():
            if name not in campaign_name:
                continue
            key = (title, media, cid)
            spec = (start, end, enabled)
            if key in jobs and jobs[key] != spec:
                if is_update_target((name, start, end, title, enabled), today) or is_update_target((name, *jobs[key][:2], title, jobs[key][2]), today):
                    raise ExportError("Conflicting Google campaign settings for the same destination.")
            else:
                jobs[key] = spec
    updates, cache = {}, {}
    for (title, media, cid), (start, end, enabled) in jobs.items():
        if not is_update_target(("", start, end, title, enabled), today):
            continue
        until = min(end, today - timedelta(days=1))
        key = (media, cid, start, until)
        if key not in cache:
            cache[key] = google_campaign_rows(api, cid, media, start, until, report)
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
    return (media, row[13])


def existing_report_rows(spreadsheet, title, grid_width):
    owned_range = "A:" + chr(64 + min(grid_width, len(HEADERS)))
    values = spreadsheet.values_get(sheet_range(title, owned_range), params={
        "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER",
    }).get("values", [])
    if not values:
        return [], False
    # Accept the previous FB-only and FB/Google schemas.
    legacy = 12 if values[0] == HEADERS[:11] + ["campaign_id"] else (
        13 if values[0] == HEADERS[:11] + ["CV", "campaign_id"] else 0
    )
    if not legacy and values[0] != HEADERS:
        raise ExportError("Destination sheet has an incompatible header; existing data retained.")
    formulas = spreadsheet.values_get(sheet_range(title, owned_range), params={
        "valueRenderOption": "FORMULA",
    }).get("values", [])
    if any(isinstance(v, str) and v.startswith("=") for row in formulas for v in row):
        raise ExportError("Destination report contains formulas; existing data retained.")
    rows = []
    for row in values[1:]:
        if not row or all(v == "" for v in row):
            continue
        if legacy:
            if len(row) != legacy:
                raise ExportError("Destination legacy report contains incompatible data; existing data retained.")
            # The old total CV cannot be attributed to either action.
            # Leave both action values blank for retained legacy rows.
            row = row[:11] + ["", ""] + [row[-1]]
        if (len(row) != len(HEADERS) or row[0] not in {MEDIA_NAME, "Facebook広告", *GOOGLE_MEDIA.values()} or row[1] not in SCOPE_ORDER
                or not isinstance(row[13], str) or not re.fullmatch(r"[0-9]+", row[13])):
            raise ExportError("Destination report contains incompatible data; existing data retained.")
        for i in (2, 3):
            if row[i] != "":
                if type(row[i]) not in (int, float) or row[i] != int(row[i]):
                    raise ExportError("Destination report contains an invalid date.")
                row[i] = int(row[i])
        rows.append(row)
    return rows, legacy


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
        old_rows, legacy = existing_report_rows(spreadsheet, title, sheet["gridProperties"]["columnCount"]) if sheet is not None else ([], False)
        # Zero-row campaigns are absent from replacements and remain untouched.
        data_rows = [r for r in old_rows if report_key(r) not in replacements]
        for new_rows in replacements.values():
            data_rows.extend(new_rows)
        for row in data_rows:
            if row[1] == "hour":
                row[4] = normalize_hour(row[4])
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
        if legacy:
            # Clear the inherited TEXT format on the former campaign_id column.
            commands.append({"repeatCell": {
                "range": {"sheetId": sheet_id, "startColumnIndex": legacy - 1, "endColumnIndex": legacy},
                "cell": {}, "fields": "userEnteredFormat.numberFormat",
            }})
        commands.extend([
            {"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": width},
                "rows": [{"values": [raw_cell(v) for v in row]} for row in rows],
                "fields": "userEnteredValue",
            }},
            column_format(sheet_id, 2, 4, "DATE", "yyyy-mm-dd"),
            column_format(sheet_id, 13, 14, "TEXT", "@"),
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
    report("Meta / Google Ads report start")
    token, account_id, spreadsheet_id, service_account = load_config()
    spreadsheet = connect_sheet(spreadsheet_id, service_account)
    configs = read_campaign_config(spreadsheet)
    if not any(c[4] for c in configs):
        report("No enabled campaigns; existing data retained.")
        return
    timezone = get_account_timezone(token, account_id, report)
    today = datetime.now(timezone).date()
    updates = collect_all_data(token, account_id, configs, today, report)
    google = GoogleAdsREST(google_config(), report)
    google_updates = collect_google_data(google, configs, google.today(), report)
    for title, replacements in google_updates.items():
        updates.setdefault(title, {}).update(replacements)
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
