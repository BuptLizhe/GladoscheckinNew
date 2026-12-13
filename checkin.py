import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright
from pypushdeer import PushDeer


ORIGIN = "https://glados.rocks"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


class CheckinError(Exception):
    """Only include diagnostics safe for public Actions logs."""


def request_json(session, method, endpoint, **kwargs):
    try:
        response = session.request(
            method, f"{ORIGIN}/api/user/{endpoint}", timeout=(10, 20),
            allow_redirects=False, **kwargs
        )
    except (requests.RequestException, ValueError) as exc:
        raise CheckinError(f"{endpoint}: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise CheckinError(f"{endpoint}: HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise CheckinError(f"{endpoint}: invalid JSON") from None
    if not isinstance(body, dict):
        raise CheckinError(f"{endpoint}: unexpected JSON format")
    return body


def diagnostic(body):
    code = body.get("code")
    code = code if isinstance(code, int) else "unknown"
    message = str(body.get("message", "")).lower()
    if any(word in message for word in ("login", "log in", "cookie", "unauthorized", "登录")):
        return f"code={code}, login required; refresh COOKIES"
    return f"code={code}"


CHECKIN_PAGE = f"{ORIGIN}/console/checkin"


def daily_points(session, today):
    # Only count check-in credits, never other points or yesterday's balance.
    body = request_json(session, "GET", "points/trend?days=30")
    data = body.get("data")
    rows = data.get("days") if isinstance(data, dict) else None
    if body.get("code") != 0 or not isinstance(rows, list):
        raise CheckinError(f"points/trend: {diagnostic(body)}")
    for row in rows:
        if isinstance(row, dict) and row.get("date") == today:
            value = row.get("checkin")
            if type(value) in (int, float) and value >= 0:
                return value
    raise CheckinError(f"未找到 {today} 的有效签到明细，请核对 {CHECKIN_PAGE}")


def submit_on_website(cookie):
    # Only press the official enabled Checkin button. Never interact with a CAPTCHA.
    cookies = []
    for part in cookie.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name and value:
            cookies.append({"name": name, "value": value, "url": ORIGIN + "/",
                            "secure": True, "httpOnly": True})
    with sync_playwright() as playwright:
        with playwright.chromium.launch(channel="chrome") as browser:
            context = browser.new_context(user_agent=USER_AGENT, timezone_id="Asia/Hong_Kong")
            context.add_cookies(cookies)
            page = context.new_page()
            page.goto(CHECKIN_PAGE, wait_until="domcontentloaded", timeout=30000)
            button = page.get_by_role("button", name=re.compile(r"^Check[ -]?in$", re.I),
                                      disabled=False)
            try:
                button.wait_for(timeout=20000)
            except BrowserTimeout:
                if page.get_by_text("Verification required", exact=True).is_visible():
                    raise CheckinError(f"需要真人验证，请打开 {CHECKIN_PAGE} 完成签到") from None
                raise CheckinError(f"未找到可用的签到按钮，请检查 {CHECKIN_PAGE}") from None
            if not page.url.startswith(ORIGIN + "/console/checkin"):
                raise CheckinError("签到页面发生跳转，请检查 COOKIES")
            button.click(timeout=5000)
            try:
                result = re.compile(r"Checkin! Got|Checkin Repeats!|Today's observation logged")
                page.get_by_text(result).first.wait_for(timeout=12000)
            except BrowserTimeout:
                pass  # The dated ledger below is authoritative even if the wording changes.


def check_account(cookie):
    today = datetime.now(ZoneInfo("Asia/Hong_Kong")).date().isoformat()
    with requests.Session() as session:
        session.headers.update({
            "Cookie": cookie, "User-Agent": USER_AGENT,
            "Origin": ORIGIN, "Referer": CHECKIN_PAGE,
        })
        status = request_json(session, "GET", "status")
        data = status.get("data")
        if not isinstance(data, dict) or not data:
            raise CheckinError(f"status: {diagnostic(status)}. 请检查 COOKIES 和 User-Agent")

        points = daily_points(session, today)
        if points > 0:
            outcome = "今日已签到"
        else:
            try:
                submit_on_website(cookie)
            except BrowserError as exc:
                raise CheckinError(f"Chrome: {type(exc).__name__}，请检查 {CHECKIN_PAGE}") from None
            for delay in (0, 2, 5):
                time.sleep(delay)
                points = daily_points(session, today)
                if points > 0:
                    break
            else:
                raise CheckinError(f"签到后未查到当日入账，请核实 {CHECKIN_PAGE}")
            outcome = "签到成功"

    try:
        days = f"{int(float(data.get('leftDays')))} 天"
    except (ValueError, TypeError, OverflowError):
        days = "未知"
    details = f"{data.get('email', '')} | {outcome} | P: {points} | 剩余: {days}"
    return outcome, details


def main():
    pushkey = os.environ.pop("SENDKEY", "")
    cookies = [c.strip() for c in os.environ.pop("COOKIES", "").split("&") if c.strip()]
    if not cookies:
        raise SystemExit("COOKIES is empty. Set the repository secret before running.")

    counts = {"签到成功": 0, "今日已签到": 0, "签到失败": 0}
    details = []
    for index, cookie in enumerate(cookies, 1):
        try:
            outcome, detail = check_account(cookie)
            print(f"账号 {index}: {outcome}")
        except CheckinError as exc:
            outcome = "签到失败"
            detail = f"账号 {index}: {outcome} ({exc})"
            print(f"::error::{detail}")
        counts[outcome] += 1
        details.append(detail)

    title = "GLaDOS | " + ", ".join(f"{key} {value}" for key, value in counts.items())
    print(title)
    if pushkey:
        try:
            PushDeer(pushkey=pushkey).send_text(title, desp="\n".join(details))
        except Exception as exc:
            raise SystemExit(f"PushDeer: {type(exc).__name__}") from None
    return 1 if counts["签到失败"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
