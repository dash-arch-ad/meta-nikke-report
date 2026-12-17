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
SHEET_NAME = "gitreport"
SPEND_DIVISOR = 0.4

MEDIA_NAME = "FB"

# 標準ウェブサイト購入（Purchase）イベント
PURCHASE_ACTION_TYPES = {
    "offsite_conversion.fb_pixel_purchase"
}

ATTRIBUTION_WINDOWS = ["1d_view", "7d_click"]

HEADERS = [
    "media", "scope", "month", "day", "hour",
    "campaign_name", "adset_name", "ad_name", "audience", "asset", "asset_type",
    "cv_view_1d", "cv_click7d", "all_cv_プロ採用CTAクリック",
    "all_cv_全店_問い合わせ", "spend_fee", "impressions", "clicks",
]

GOOGLE_CONVERSION_ACTIONS = ("プロ採用CTAクリック", "全店_問い合わせ")

# 前回のテスト出力だけは同じ18列のまま安全に上書きできる。
PREVIOUS_HEADERS = HEADERS[:13] + [
    "all_cv_CTAボタンクリック", "all_cv_体験申込完了",
] + HEADERS[15:]

META_SCOPES = ["month", "day", "hour", "ad", "gender", "age", "pf"]
SCOPE_ORDER = [*META_SCOPES, "asset"]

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
            if not isinstance(item.get("campaign_id"), str) or not re.fullmatch(r"[0-9]+", item["campaign_id"]):
                raise ExportError("Meta API returned an invalid campaign ID.")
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
        audience, "", "", cv_view_1d, cv_click7d, "", "", "", "", "",
    ]


def row_sort_key(row):
    return (SCOPE_ORDER.index(row[1]), row[2] if isinstance(row[2], int) else -1,
            row[3] if isinstance(row[3], int) else -1,
            row[4] if isinstance(row[4], int) else -1, *map(str, row[5:11]), row[0])


def collect_meta_data(token, account_id, start, end, report=print):
    rows = []
    for scope in META_SCOPES:
        report("Meta acquisition scope=%s" % scope)
        records = fetch_insights(token, account_id, scope, start, end, report)
        rows.extend(build_row(scope, record) for record in records)
    return rows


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

# GAQL: conversion-action segments cannot be combined with delivery metrics.
# Query separately and merge using campaign/ad/asset identities, not names alone.
GOOGLE_DEFINITIONS = {
    "month": ("campaign", "segments.month"),
    "day": ("campaign", "segments.date"),
    "hour": ("campaign", "segments.hour"),
    "ad": ("ad_group_ad", "ad_group.id, ad_group.name, ad_group_ad.ad.id, ad_group_ad.ad.name"),
    "gender": ("gender_view", "ad_group_criterion.gender.type"),
    "age": ("age_range_view", "ad_group_criterion.age_range.type"),
    "pf": ("campaign", "segments.ad_network_type"),
    "asset": ("ad_group_ad_asset_view",
              "ad_group.id, ad_group.name, ad_group_ad.ad.id, ad_group_ad.ad.name, "
              "ad_group_ad_asset_view.asset, ad_group_ad_asset_view.field_type, segments.date"),
}


def decimal_metric(value):
    if type(value) not in (int, float, str):
        raise ValueError
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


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


def valid_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ValueError
    return value


def google_dimensions(item, scope, start, end):
    c, seg = item["campaign"], item.get("segments", {})
    cid = valid_id(c["id"])
    name = c["name"]
    if not isinstance(name, str) or not name:
        raise ValueError
    media = GOOGLE_MEDIA[c["advertisingChannelType"]]
    month = day = hour = group = ad = audience = asset_type = asset_id = ""
    identity = ()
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
        hour = seg.get("hour", 0)
        if type(hour) is not int or not 0 <= hour <= 23:
            raise ValueError
    elif scope in {"ad", "asset"}:
        ag, a = item["adGroup"], item["adGroupAd"]["ad"]
        group, ad = ag["name"], a.get("name") or valid_id(a["id"])
        if not isinstance(group, str) or not isinstance(ad, str):
            raise ValueError
        identity = (valid_id(ag["id"]), valid_id(a["id"]))
        if scope == "asset":
            # 日別に実績を取得するが、集計キーには日付を入れない。
            # 当月全体のアセット別実績を1行にまとめる。
            d = date.fromisoformat(seg["date"])
            if not start <= d <= end:
                raise ValueError
            view = item["adGroupAdAssetView"]
            resource = view["asset"]
            match = re.fullmatch(r"customers/[0-9]+/assets/([0-9]+)", resource)
            if not match:
                raise ValueError
            asset_id = match.group(1)
            asset_type = view["fieldType"]
            if not isinstance(asset_type, str) or not asset_type:
                raise ValueError
            # Asset ID and usage type both matter; one asset can be reused.
            identity += (asset_id, asset_type)
    elif scope == "gender":
        audience = GOOGLE_GENDER.get(item["adGroupCriterion"]["gender"]["type"], "不明")
    elif scope == "age":
        audience = GOOGLE_AGE.get(item["adGroupCriterion"]["ageRange"]["type"], "UNDETERMINED")
    elif scope == "pf":
        network = seg.get("adNetworkType", "UNKNOWN")
        audience = GOOGLE_NETWORK.get(network, network)
    dims = (media, scope, month, day, hour, name, group, ad, audience, asset_id, asset_type)
    return (cid, identity, dims)


def asset_contents(api, ids):
    # Separate metadata query avoids incompatible field combinations.
    lookup = {}
    ids = sorted(set(ids))
    for offset in range(0, len(ids), 200):
        batch = ids[offset:offset + 200]
        query = ("SELECT asset.id, asset.text_asset.text, asset.image_asset.full_size.url, "
                 "asset.youtube_video_asset.youtube_video_id FROM asset WHERE asset.id IN ("
                 + ",".join(batch) + ")")
        for row in api.search(query):
            try:
                asset = row["asset"]
                aid = valid_id(asset["id"])
                if aid not in batch:
                    raise ValueError
                text = asset.get("textAsset", {}).get("text", "")
                image = asset.get("imageAsset", {}).get("fullSize", {}).get("url", "")
                video = asset.get("youtubeVideoAsset", {}).get("youtubeVideoId", "")
                if any(not isinstance(v, str) for v in (text, image, video)):
                    raise ValueError
                if video and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
                    raise ValueError
                if image and not image.startswith("https://"):
                    raise ValueError
                lookup[aid] = text or image or ("https://www.youtube.com/watch?v=" + video if video else "")
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ExportError("Google Ads API returned invalid asset metadata.") from None
    return lookup


def collect_google_data(api, start, end, report=print):
    rows = []
    for scope in SCOPE_ORDER:
        report("Google Ads acquisition scope=%s" % scope)
        resource, fields = GOOGLE_DEFINITIONS[scope]
        prefix = f"SELECT campaign.id, campaign.name, campaign.advertising_channel_type, {fields}, "
        suffix = (f" FROM {resource} WHERE "
                  "campaign.advertising_channel_type IN ('SEARCH','DEMAND_GEN') "
                  f"AND segments.date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'")
        # CV内訳の取得と配信指標の取得を分離し、費用の二重集計を防ぐ。
        # アセットのみ segments.date をSELECTにも含めて日別に取得する。
        delivery_query = prefix + "metrics.cost_micros, metrics.impressions, metrics.clicks" + suffix
        cv_query = prefix + "segments.conversion_action_name, metrics.all_conversions" + suffix
        grouped = {}
        diagnostics = {media: {"delivery_rows": 0, "delivery_nonzero": 0,
                               "cv_rows": 0, "matched_cv_rows": [0, 0],
                               "zero_groups": 0, "output_rows": 0, "no_asset_content": 0}
                       for media in GOOGLE_MEDIA.values()}
        for query, is_cv in ((delivery_query, False), (cv_query, True)):
            for item in api.search(query):
                try:
                    key = google_dimensions(item, scope, start, end)
                    metrics = item.get("metrics", {})
                    if not isinstance(metrics, dict):
                        raise ValueError
                    stats = diagnostics[key[2][0]]
                    # 採用CTA、問い合わせ、費用（micros）、インプ、クリック
                    totals = grouped.setdefault(key, [0.0, 0.0, 0, 0, 0])
                    if is_cv:
                        action = item.get("segments", {}).get("conversionActionName")
                        if not isinstance(action, str) or not action:
                            raise ValueError
                        count = decimal_metric(metrics.get("allConversions", 0))
                        stats["cv_rows"] += 1
                        if action in GOOGLE_CONVERSION_ACTIONS:
                            index = GOOGLE_CONVERSION_ACTIONS.index(action)
                            stats["matched_cv_rows"][index] += 1
                            totals[index] += count
                            if not math.isfinite(totals[index]):
                                raise ValueError
                    else:
                        delivery = [
                            integer_metric(metrics.get("costMicros", 0)),
                            integer_metric(metrics.get("impressions", 0)),
                            integer_metric(metrics.get("clicks", 0)),
                        ]
                        stats["delivery_rows"] += 1
                        stats["delivery_nonzero"] += int(any(delivery))
                        for i, value in enumerate(delivery, 2):
                            totals[i] += value
                except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                    raise ExportError("Google Ads API returned invalid report data.") from None
        # 集計期間中に実績のないエンティティを除外する。
        # 現在の配信ステータスだけでは除外しない（過去の実績を維持するため）。
        nonzero = {}
        for key, totals in grouped.items():
            if any(value != 0 for value in totals):
                nonzero[key] = totals
            else:
                diagnostics[key[2][0]]["zero_groups"] += 1
        assets = asset_contents(api, [k[2][9] for k in nonzero]) if scope == "asset" else {}
        for (_, _, dims), totals in nonzero.items():
            values = list(dims)
            stats = diagnostics[dims[0]]
            if scope == "asset":
                values[9] = assets.get(dims[9], "")
                if not values[9]:
                    # テキスト・画像・動画URLのないタイプは既存仕様どおり対象外。
                    stats["no_asset_content"] += 1
                    continue
            cv = [int(v) if v.is_integer() else v for v in totals[:2]]
            spend_fee = totals[2] / 1_000_000 / SPEND_DIVISOR
            rows.append([*values, "", "", *cv, spend_fee, totals[3], totals[4]])
            stats["output_rows"] += 1
        # API応答の生データ、アカウントID、キャンペーン名、実績値は出さない。
        # 指標の有無を行数だけで判別できるようにする。
        for channel, media in GOOGLE_MEDIA.items():
            stats = diagnostics[media]
            report("Google %s scope=%s delivery_rows=%d delivery_nonzero=%d "
                   "cv_rows=%d matched_cta_rows=%d matched_inquiry_rows=%d "
                   "zero_groups_removed=%d no_asset_content=%d output_rows=%d" %
                   (channel, scope, stats["delivery_rows"], stats["delivery_nonzero"],
                    stats["cv_rows"], *stats["matched_cv_rows"], stats["zero_groups"],
                    stats["no_asset_content"], stats["output_rows"]))
            if scope == "asset" and stats["delivery_nonzero"] == 0:
                report("Google %s asset: no nonzero delivery metrics returned for the period." % channel)
    return rows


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


PUBLICATION_KEY = "meta_google_test_gitreport_publication"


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


def validate_destination(spreadsheet, title, grid_width):
    owned_range = "A:" + chr(64 + min(grid_width, len(HEADERS)))
    values = spreadsheet.values_get(sheet_range(title, owned_range), params={
        "valueRenderOption": "FORMULA",
    }).get("values", [])
    if not values:
        return
    if values[0] not in (HEADERS, PREVIOUS_HEADERS):
        raise ExportError("gitreport header mismatch. Back up existing data and use an empty sheet.")
    for row in values[1:]:
        if not row or all(v == "" for v in row):
            continue
        if (len(row) > len(HEADERS) or len(row) < 2
                or row[0] not in {MEDIA_NAME, *GOOGLE_MEDIA.values()} or row[1] not in SCOPE_ORDER
                or any(isinstance(v, str) and v.startswith("=") for v in row)):
            raise ExportError("gitreport contains non-report data or formulas; existing data retained.")


def write_to_sheet(spreadsheet, data_rows, report=print):
    if not data_rows:
        report("No report rows; existing data retained.")
        return
    if any(len(row) != len(HEADERS) for row in data_rows):
        raise ExportError("Invalid report width.")
    data_rows.sort(key=row_sort_key)
    rows = [HEADERS, *data_rows]
    height, width = len(rows), len(HEADERS)
    metadata = spreadsheet.fetch_sheet_metadata(params={"fields":
        "sheets(properties(sheetId,title,gridProperties)),developerMetadata(metadataId,metadataKey)"
    })
    properties = [sheet["properties"] for sheet in metadata["sheets"]]
    by_title = {p["title"]: p for p in properties}
    sheet = by_title.get(SHEET_NAME)
    commands = []
    if sheet is None:
        if any(t.casefold() == SHEET_NAME.casefold() for t in by_title):
            raise ExportError("Destination sheet name conflicts with an existing sheet.")
        in_use = {p["sheetId"] for p in properties}
        sheet_id = 1
        while sheet_id in in_use:
            sheet_id += 1
        commands.append({"addSheet": {"properties": {
            "sheetId": sheet_id, "title": SHEET_NAME,
            "gridProperties": {"rowCount": height, "columnCount": width, "frozenRowCount": 1},
        }}})
    else:
        sheet_id = sheet["sheetId"]
        grid = sheet["gridProperties"]
        validate_destination(spreadsheet, SHEET_NAME, grid["columnCount"])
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
        {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                      "startColumnIndex": 11, "endColumnIndex": 13},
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
    report('gitreport出力完了 / データ%s行' % len(data_rows))


def main(report=print):
    report("Meta / Google Ads monthly test report start")
    token, account_id, spreadsheet_id, service_account = load_config()
    spreadsheet = connect_sheet(spreadsheet_id, service_account)
    # レポート日付は日本時間の実行日を基準に統一。当日データは除外。
    today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    start, end = first_day_of_month(today), today - timedelta(days=1)
    if start > end:
        report("No completed days in the current month; existing data retained.")
        return
    report("Report period %s to %s" % (start.isoformat(), end.isoformat()))
    meta_rows = collect_meta_data(token, account_id, start, end, report)
    google = GoogleAdsREST(google_config(), report)
    google_rows = collect_google_data(google, start, end, report)
    # 両媒体の取得が成功した後、gitreportだけを一括上書きする。
    write_to_sheet(spreadsheet, [*meta_rows, *google_rows], report)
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
