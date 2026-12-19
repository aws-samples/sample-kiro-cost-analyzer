#!/usr/bin/env python3
"""Build an Excel usage report (by user, by month, by area) from a deployed KCA.

The Users-tab CSV/JSON exports have a fixed set of columns and, on some
deployments, ignore the date range. This script reads the same API the web app
uses and writes an ``.xlsx`` workbook with:

* Summary            period, account totals and the monthly account table
* Users              one row per user; fill in the "Area / Team" column
* Credits by month   user x month credits (area comes from the Users sheet)
* Messages by month  user x month messages
* By area            credits per area and month, live ``SUMIFS`` formulas

Edit the "Area / Team" column (Users sheet, column F) or the area list in the
"By area" sheet and the totals update by themselves. To keep the areas you
already typed, pass the previous report with ``--areas``.

Requirements: Python 3.9+ and ``pip install xlsxwriter`` (plus ``openpyxl`` if
you use ``--areas``). Admin access is required (the endpoints are admin-only).

Examples:
    python usage_report.py --site https://dxxxxxxxx.cloudfront.net
    python usage_report.py --site https://dxxxxxxxx.cloudfront.net \
        --start 2026-08-01 --end 2026-12-19 --areas previous-report.xlsx

Dates: when --start/--end are omitted you are asked for them (Enter accepts the
default shown). Login: you are asked for your KCA e-mail and password (never stored). To use an
existing token instead, put it in a file and pass ``--token-file .bearer`` or set
``KCA_TOKEN``.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

try:
    import xlsxwriter
    from xlsxwriter.utility import xl_col_to_name
except ImportError:  # pragma: no cover - friendly message for non-developers
    sys.exit("Missing dependency. Run:  pip install xlsxwriter")

# Layout contract shared with the in-app report: the Users sheet is the second
# sheet, column A is the user id and column F is "Area / Team".
USERS_SHEET = "Users"
AREA_COLUMN = 5  # zero-based index of column F
SPARE_AREA_ROWS = 15
MAX_WORKERS = 4
TIER_NOTE = "Tier is each user's current plan, not a history."


# ── HTTP helpers ─────────────────────────────────────────────────────────────

class ApiError(Exception):
    """HTTP error returned by the API."""

    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def _http_json(url: str, *, data: dict | None = None, headers: dict | None = None,
               method: str | None = None, retries: int = 3):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310 - https only
                return json.loads(resp.read().decode() or "null")
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise ApiError(exc.code, exc.read().decode(errors="replace")[:300]) from exc
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise SystemExit(f"Network error: {exc.reason}") from exc


def _https(url: str) -> str:
    if not url.startswith("https://"):
        sys.exit(f"Only https URLs are accepted: {url}")
    return url


def discover_settings(site: str) -> dict:
    """Read API URL, Cognito region and client id from the site's JS bundle."""
    site = _https(site.rstrip("/"))
    with urllib.request.urlopen(site + "/", timeout=60) as resp:  # nosec B310
        html = resp.read().decode(errors="replace")
    bundles = re.findall(r'src="(/assets/[^"]+\.js)"', html)
    for path in bundles:
        with urllib.request.urlopen(site + path, timeout=120) as resp:  # nosec B310
            js = resp.read().decode(errors="replace")
        api = re.search(r"https://[a-z0-9]+\.execute-api\.[a-z0-9-]+\.amazonaws\.com/[A-Za-z0-9_-]+", js)
        pool = re.search(r"UserPoolId:\s*[`'\"]([a-z0-9-]+_[A-Za-z0-9]+)[`'\"]", js)
        client = re.search(r"ClientId:\s*[`'\"]([a-z0-9]+)[`'\"]", js)
        if api and pool and client:
            return {"api": api.group(0), "region": pool.group(1).split("_")[0], "client_id": client.group(1)}
    sys.exit("Could not read the API and login settings from the site. "
             "Pass --api-url, --region and --client-id.")


# ── Authentication ───────────────────────────────────────────────────────────

def login(region: str, client_id: str) -> str:
    """Sign in with e-mail and password (Cognito USER_PASSWORD_AUTH); return the id token."""
    email = input("KCA e-mail: ").strip()
    password = getpass.getpass("Password (not stored): ")
    resp = _http_json(
        f"https://cognito-idp.{region}.amazonaws.com/",
        data={
            "AuthFlow": "USER_PASSWORD_AUTH",
            "ClientId": client_id,
            "AuthParameters": {"USERNAME": email, "PASSWORD": password},
        },
        headers={
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth",
        },
        method="POST",
        retries=0,
    )
    if "AuthenticationResult" not in resp:
        sys.exit(f"Login needs an extra step ({resp.get('ChallengeName')}). "
                 "Log in once in the web app, or use --token-file.")
    return resp["AuthenticationResult"]["IdToken"]


def get_token(args, settings: dict) -> str:
    token = os.environ.get("KCA_TOKEN")
    if args.token_file:
        with open(args.token_file, encoding="utf-8") as fh:
            token = fh.read()
    if token:
        return re.sub(r"^\s*bearer\s+", "", token.strip(), flags=re.I).strip()
    return login(settings["region"], settings["client_id"])


# ── Data collection ──────────────────────────────────────────────────────────

class Api:
    def __init__(self, base: str, token: str):
        self.base = _https(base.rstrip("/"))
        self.headers = {"Authorization": f"Bearer {token}"}

    def get(self, path: str, params: dict | None = None):
        query = "?" + urllib.parse.urlencode(params) if params else ""
        try:
            return _http_json(f"{self.base}{path}{query}", headers=self.headers)
        except ApiError as exc:
            if exc.status in (401, 403):
                sys.exit("Not authorized (expired token or not an admin). Sign in again.")
            raise


def fetch_inputs(api: Api, start: str, end: str) -> dict:
    """Read roster, monthly account totals and per-user daily usage for the period."""
    users, token = [], None
    while True:
        params = {"limit": "50"}
        if token:
            params["nextToken"] = token
        page = api.get("/api/usage", params)
        users.extend(page.get("users", []))
        token = page.get("nextToken")
        if not token:
            break

    account = api.get("/api/usage/account", {"startDate": start, "endDate": end, "granularity": "month"})
    period = {"startDate": start, "endDate": end}

    def one(user: dict):
        uid = urllib.parse.quote(user["userId"], safe="")
        try:
            detail = api.get(f"/api/usage/{uid}/details", period)
        except ApiError as exc:
            if exc.status == 404:  # no data in the period
                return user, None
            raise
        return user, detail.get("dailyUsage", [])

    daily: dict[str, list[dict]] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for user, rows in pool.map(one, users):
            done += 1
            print(f"\rReading users {done}/{len(users)}", end="", flush=True)
            if rows:
                daily[user["userId"]] = rows
    print()
    return {"users": [u for u in users if u["userId"] in daily], "daily": daily, "account": account}


# ── Aggregation ──────────────────────────────────────────────────────────────

def months_between(start: str, end: str) -> list[str]:
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def aggregate(inputs: dict, months: list[str]) -> list[dict]:
    """One dict per user: monthly credits/overage/messages/interactions and totals."""
    rows = []
    for user in inputs["users"]:
        per_month = {m: {"credits": 0.0, "overage": 0.0, "messages": 0, "interactions": 0} for m in months}
        for d in inputs["daily"][user["userId"]]:
            bucket = per_month.get(d["date"][:7])
            if bucket is None:
                continue
            bucket["credits"] += float(d.get("credits") or 0)
            bucket["overage"] += float(d.get("overageCredits") or 0)
            bucket["messages"] += int(d.get("messages") or 0)
            bucket["interactions"] += int(d.get("interactions") or 0)
        rows.append({
            "userId": user["userId"],
            "name": user.get("displayName") or user["userId"],
            "username": user.get("userName") or "",
            "tier": user.get("subscriptionTier") or "",
            "lastActive": user.get("lastActiveDate") or "",
            "monthly": per_month,
            "credits": sum(b["credits"] for b in per_month.values()),
            "overage": sum(b["overage"] for b in per_month.values()),
            "messages": sum(b["messages"] for b in per_month.values()),
            "interactions": sum(b["interactions"] for b in per_month.values()),
        })
    rows.sort(key=lambda r: r["credits"], reverse=True)
    return rows


def read_areas(path: str) -> dict[str, str]:
    """Read user id -> area from a previous report (Users sheet, columns A and F)."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        sys.exit("--areas needs openpyxl. Run:  pip install openpyxl")
    wb = load_workbook(path, read_only=True, data_only=True)
    if len(wb.worksheets) < 2:
        sys.exit(f"{path} does not look like a usage report.")
    areas: dict[str, str] = {}
    for row in wb.worksheets[1].iter_rows(min_row=2, values_only=True):
        if row and row[0] and len(row) > AREA_COLUMN and row[AREA_COLUMN]:
            areas[str(row[0])] = str(row[AREA_COLUMN]).strip()
    return areas


# ── Workbook ─────────────────────────────────────────────────────────────────

def write_workbook(path: str, rows: list[dict], months: list[str], inputs: dict,
                   areas: dict[str, str], start: str, end: str) -> None:
    wb = xlsxwriter.Workbook(path)
    f_head = wb.add_format({"bold": True, "bg_color": "#D9E1F2", "border": 1, "text_wrap": True, "valign": "top"})
    f_bold = wb.add_format({"bold": True})
    f_title = wb.add_format({"bold": True, "font_size": 14})
    f_num = wb.add_format({"num_format": "#,##0.00"})
    f_int = wb.add_format({"num_format": "#,##0"})
    f_input = wb.add_format({"bg_color": "#FFF2CC", "border": 1})
    f_bnum = wb.add_format({"bold": True, "num_format": "#,##0.00", "top": 1})
    f_blabel = wb.add_format({"bold": True, "top": 1})
    f_note = wb.add_format({"italic": True, "font_color": "#595959", "text_wrap": True})

    n = len(rows)
    first_month_col = 2  # Credits/Messages sheets: A name, B area, C.. months
    last_row = n + 1  # 1-based row of the last user row in the *_by_month sheets

    # Summary ----------------------------------------------------------------
    ws = wb.add_worksheet("Summary")
    ws.write_string(0, 0, "Kiro usage report", f_title)
    ws.write_string(1, 0, "Period")
    ws.write_string(1, 1, f"{start} to {end}")
    ws.write_string(2, 0, "Generated")
    ws.write_string(2, 1, datetime.now().strftime("%Y-%m-%d %H:%M"))
    ws.write_string(3, 0, "Users with usage")
    ws.write_number(3, 1, n, f_int)
    ws.write_string(5, 0, "Account totals by month (all users, from the account endpoint)", f_bold)
    for c, h in enumerate(["Month", "Credits", "Overage credits", "Messages", "Conversations"]):
        ws.write_string(6, c, h, f_head)
    r = 7
    for item in inputs["account"].get("timeline", []):
        ws.write_string(r, 0, str(item["period"]))
        ws.write_number(r, 1, float(item.get("totalCredits", 0)), f_num)
        ws.write_number(r, 2, float(item.get("totalOverageCredits", 0)), f_num)
        ws.write_number(r, 3, int(item.get("totalMessages", 0)), f_int)
        ws.write_number(r, 4, int(item.get("totalConversations", 0)), f_int)
        r += 1
    ws.merge_range(r + 1, 0, r + 3, 4,
                   "The first and last month can be partial when the period does not start on day 1 "
                   "or end on the last day. Fill in 'Area / Team' on the Users sheet (yellow cells); "
                   "the 'By area' sheet updates by itself.", f_note)
    ws.merge_range(r + 4, 0, r + 4, 4, TIER_NOTE, f_note)
    ws.set_column(0, 0, 34)
    ws.set_column(1, 4, 18)

    # Users ------------------------------------------------------------------
    ws = wb.add_worksheet(USERS_SHEET)
    heads = ["User ID", "Name", "Username / e-mail", "Tier", "Last active", "Area / Team",
             "Credits (period)", "Overage credits", "Messages", "Interactions"]
    for c, h in enumerate(heads):
        ws.write_string(0, c, h, f_head)
    ws.write_comment(0, 3, TIER_NOTE, {"x_scale": 2, "y_scale": 0.6})
    for i, u in enumerate(rows, start=1):
        ws.write_string(i, 0, u["userId"])
        ws.write_string(i, 1, u["name"])
        ws.write_string(i, 2, u["username"])
        ws.write_string(i, 3, u["tier"])
        ws.write_string(i, 4, u["lastActive"])
        area = areas.get(u["userId"], "")
        if area:
            ws.write_string(i, 5, area, f_input)
        else:
            ws.write_blank(i, 5, None, f_input)
        ws.write_number(i, 6, u["credits"], f_num)
        ws.write_number(i, 7, u["overage"], f_num)
        ws.write_number(i, 8, u["messages"], f_int)
        ws.write_number(i, 9, u["interactions"], f_int)
    ws.freeze_panes(1, 2)
    ws.autofilter(0, 0, max(n, 1), len(heads) - 1)
    ws.set_column(0, 0, 38)
    ws.set_column(1, 2, 30)
    ws.set_column(3, 4, 14)
    ws.set_column(5, 5, 24)
    ws.set_column(6, 9, 16)

    # Credits / Messages by month -------------------------------------------
    def by_month(sheet: str, key: str, fmt):
        w = wb.add_worksheet(sheet)
        w.write_string(0, 0, "Name", f_head)
        w.write_string(0, 1, "Area / Team", f_head)
        for j, m in enumerate(months):
            w.write_string(0, first_month_col + j, m, f_head)
        total_col = first_month_col + len(months)
        w.write_string(0, total_col, "Total", f_head)
        last_col_name = xl_col_to_name(total_col - 1)
        for i, u in enumerate(rows, start=1):
            w.write_string(i, 0, u["name"])
            area = areas.get(u["userId"], "")
            w.write_formula(i, 1, f'=IF({USERS_SHEET}!F{i + 1}="","",{USERS_SHEET}!F{i + 1})', None, area)
            for j, m in enumerate(months):
                w.write_number(i, first_month_col + j, u["monthly"][m][key], fmt)
            w.write_formula(i, total_col, f"=SUM(C{i + 1}:{last_col_name}{i + 1})", fmt,
                            sum(u["monthly"][m][key] for m in months))
        w.write_string(n + 1, 0, "Total", f_blabel)
        w.write_blank(n + 1, 1, None, f_blabel)
        for j in range(len(months) + 1):
            col = first_month_col + j
            name = xl_col_to_name(col)
            value = (sum(u["monthly"][months[j]][key] for u in rows) if j < len(months)
                     else sum(u["credits" if key == "credits" else "messages"] for u in rows))
            w.write_formula(n + 1, col, f"=SUM({name}2:{name}{last_row})", f_bnum, value)
        w.freeze_panes(1, 2)
        w.set_column(0, 0, 32)
        w.set_column(1, 1, 22)
        w.set_column(2, total_col, 14)
        return w

    by_month("Credits by month", "credits", f_num)
    by_month("Messages by month", "messages", f_int)

    # By area ----------------------------------------------------------------
    ws = wb.add_worksheet("By area")
    ws.write_string(0, 0, "Area / Team (type or edit names here)", f_head)
    for j, m in enumerate(months):
        ws.write_string(0, 1 + j, m, f_head)
    ws.write_string(0, 1 + len(months), "Total", f_head)
    listed = sorted({a for a in areas.values() if a}, key=str.lower)
    area_rows = len(listed) + SPARE_AREA_ROWS
    credits_sheet = "'Credits by month'"
    area_range = f"{credits_sheet}!$B$2:$B${last_row}"
    area_of = {u["userId"]: areas.get(u["userId"], "") for u in rows}
    for i in range(area_rows):
        r = i + 1
        name = listed[i] if i < len(listed) else ""
        if name:
            ws.write_string(r, 0, name, f_input)
        else:
            ws.write_blank(r, 0, None, f_input)
        for j, m in enumerate(months):
            col = xl_col_to_name(first_month_col + j)
            cache = (sum(u["monthly"][m]["credits"] for u in rows if area_of[u["userId"]] == name)
                     if name else "")
            ws.write_formula(
                r, 1 + j,
                f'=IF($A{r + 1}="","",SUMIFS({credits_sheet}!{col}$2:{col}${last_row},{area_range},$A{r + 1}))',
                f_num, cache)
        last_m = xl_col_to_name(len(months))
        total_cache = (sum(u["credits"] for u in rows if area_of[u["userId"]] == name) if name else "")
        ws.write_formula(r, 1 + len(months), f'=IF($A{r + 1}="","",SUM(B{r + 1}:{last_m}{r + 1}))', f_num, total_cache)
    un_r, tot_r = area_rows + 1, area_rows + 2
    ws.write_string(un_r, 0, "Unassigned", f_bold)
    ws.write_string(tot_r, 0, "Total", f_blabel)
    for j in range(len(months) + 1):
        col = xl_col_to_name(1 + j)
        credits_col = xl_col_to_name(first_month_col + j)
        total_value = (sum(u["monthly"][months[j]]["credits"] for u in rows) if j < len(months)
                       else sum(u["credits"] for u in rows))
        assigned = (sum(sum(u["monthly"][months[j]]["credits"] for u in rows if area_of[u["userId"]] == a)
                        for a in listed) if j < len(months)
                    else sum(u["credits"] for u in rows if area_of[u["userId"]]))
        ws.write_formula(un_r, 1 + j, f"={col}{tot_r + 1}-SUM({col}2:{col}{area_rows + 1})", f_num,
                         total_value - assigned)
        ws.write_formula(tot_r, 1 + j, f"={credits_sheet}!{credits_col}{n + 2}", f_bnum, total_value)
    ws.write_string(tot_r + 2, 0,
                    "Type each area name exactly as in the Area / Team column of the Users sheet.", f_note)
    ws.set_column(0, 0, 36)
    ws.set_column(1, 1 + len(months), 14)
    wb.close()


# ── Main ─────────────────────────────────────────────────────────────────────

def default_start(today: date, months_back: int = 5) -> str:
    y, m = today.year, today.month - months_back
    while m < 1:
        y, m = y - 1, m + 12
    return date(y, m, 1).isoformat()


def prompt_date(label: str, default: str, minimum: str | None = None) -> str:
    """Ask for a YYYY-MM-DD date; Enter accepts the default. Repeats until valid."""
    while True:
        value = input(f"{label} (YYYY-MM-DD) [{default}]: ").strip() or default
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            print("Please use the format YYYY-MM-DD, for example 2026-08-01.")
            continue
        if minimum and value < minimum:
            print(f"The end date cannot be before {minimum}.")
            continue
        return value


def main() -> None:
    p = argparse.ArgumentParser(description="Build an Excel usage report from a deployed Kiro Cost Analyzer.")
    p.add_argument("--site", default=os.environ.get("KCA_SITE"), help="CloudFront URL of the app (or env KCA_SITE)")
    p.add_argument("--start", help="first day, YYYY-MM-DD (asked for when omitted; default: first day of the month 5 months ago)")
    p.add_argument("--end", help="last day, YYYY-MM-DD (asked for when omitted; default: today)")
    p.add_argument("--areas", help="previous report (.xlsx) to reuse its Area / Team column")
    p.add_argument("--out", help="output file (default: kiro-usage-report_<start>_<end>.xlsx)")
    p.add_argument("--token-file", help="file with a token instead of typing e-mail and password")
    p.add_argument("--api-url", help="override the API URL")
    p.add_argument("--region", help="override the Cognito region")
    p.add_argument("--client-id", help="override the Cognito app client id")
    args = p.parse_args()

    today = date.today()
    interactive = sys.stdin.isatty()
    start = args.start
    if not start:
        start = prompt_date("Start date", default_start(today)) if interactive else default_start(today)
    end = args.end
    if not end:
        end = prompt_date("End date", today.isoformat(), minimum=start) if interactive else today.isoformat()
    for label, value in (("--start", start), ("--end", end)):
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            sys.exit(f"{label} must be YYYY-MM-DD, got {value!r}")
    if start > end:
        sys.exit("--start must not be after --end")

    if args.api_url and args.region and args.client_id:
        settings = {"api": args.api_url, "region": args.region, "client_id": args.client_id}
    else:
        if not args.site:
            sys.exit("Pass --site https://<your-cloudfront-domain> (or set KCA_SITE).")
        settings = discover_settings(args.site)
        settings.update({k: v for k, v in (("api", args.api_url), ("region", args.region),
                                           ("client_id", args.client_id)) if v})

    api = Api(settings["api"], get_token(args, settings))
    areas = read_areas(args.areas) if args.areas else {}
    months = months_between(start, end)
    inputs = fetch_inputs(api, start, end)
    rows = aggregate(inputs, months)
    out = args.out or f"kiro-usage-report_{start}_{end}.xlsx"
    write_workbook(out, rows, months, inputs, areas, start, end)
    print(f"Wrote {out}: {len(rows)} users, {len(months)} months, {sum(1 for r in rows if r['userId'] in areas)} with an area.")


if __name__ == "__main__":
    main()
