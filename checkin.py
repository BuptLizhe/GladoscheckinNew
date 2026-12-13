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


def submit_from_page(page):
    # Wait for the site to finish loading. Its initial Checkin button can be transient.
    statuses = {}
    submitted = False

    def observe(response):
        path = response.url.split("?")[0]
        for name in ("status", "checkin/challenge", "points/trend"):
            if path == f"{ORIGIN}/api/user/{name}":
                statuses[name] = response.status

    def is_submission(request):
        return request.method == "POST" and request.url.split("?")[0] == f"{ORIGIN}/api/user/checkin"

    def track_post(request):
        nonlocal submitted
        if is_submission(request):
            submitted = True

    page.on("response", observe)
    page.on("request", track_post)
    nav = page.goto(CHECKIN_PAGE, wait_until="domcontentloaded", timeout=30000)
    if not nav or not nav.ok:
        raise CheckinError(f"签到页加载失败，HTTP {nav.status if nav else 'unknown'}")

    button = page.get_by_role("button", name=re.compile(r"^Check[ -]?in$", re.I), disabled=False)
    verify = page.get_by_text("Verification required", exact=True).first
    done = page.get_by_text("Done for today", exact=True).first
    started = time.monotonic()
    stable_since = None
    next_report = 5
    while True:
        elapsed = time.monotonic() - started
        ready = statuses.get("checkin/challenge") == 200 and statuses.get("status") == 200
        verifying = verify.is_visible()
        enabled = ready and not verifying and button.count() == 1 and button.is_visible()
        if not enabled:
            stable_since = None
        elif stable_since is None:
            stable_since = elapsed
        elif elapsed - stable_since >= 1:
            break
        if elapsed >= next_report:
            print(f"等待 {int(elapsed)} 秒，接口状态 {statuses}，需要验证={verifying}，"
                  f"按钮就绪={enabled}，已完成提示={done.is_visible()}", flush=True)
            next_report = 20 if next_report == 5 else 60
        if elapsed >= 60:
            if verifying:
                raise CheckinError(f"等待 60 秒后仍需真人验证，未提交签到。请打开 {CHECKIN_PAGE}")
            if done.is_visible():
                raise CheckinError("官网已显示今日完成，无法验证新的签到请求")
            raise CheckinError(f"60 秒内未出现可用的签到按钮，请检查 {CHECKIN_PAGE}")
        page.wait_for_timeout(500)

    if not page.url.startswith(CHECKIN_PAGE):
        raise CheckinError("签到页面发生跳转，请检查 COOKIES")
    print(f"签到按钮在 {elapsed:.1f} 秒后就绪，准备提交一次", flush=True)
    try:
        with page.expect_response(lambda r: is_submission(r.request), timeout=20000) as pending:
            button.click(timeout=8000)
        response = pending.value
    except BrowserTimeout:
        stage = "已发出请求，等待响应超时" if submitted else "未发出请求，签到按钮操作超时"
        raise CheckinError(stage) from None
    if response.status != 200:
        raise CheckinError(f"签到请求 HTTP {response.status}")
    try:
        result = response.json()
    except ValueError:
        raise CheckinError("签到接口返回的内容不是 JSON") from None
    if not isinstance(result, dict):
        raise CheckinError("签到接口返回格式异常")
    code = result.get("code")
    repeated = result.get("repeated") is True
    print(f"签到接口 HTTP 200，{diagnostic(result)}，repeated={repeated}")
    if code == 6 and result.get("reason") == "bot":
        raise CheckinError("GLaDOS 拒绝了自动签到请求（code=6, reason=bot）")
    if code != 0 and not (code == 1 and repeated):
        raise CheckinError(f"接口未确认签到，{diagnostic(result)}")
    return repeated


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
            return submit_from_page(context.new_page())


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
        test_browser = (os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
                        and os.getenv("TEST_BROWSER") == "true")
        if points > 0 and not test_browser:
            outcome = "今日已签到"
        else:
            try:
                repeated = submit_on_website(cookie)
            except BrowserError as exc:
                raise CheckinError(f"Chrome: {type(exc).__name__}，请检查 {CHECKIN_PAGE}") from None
            for delay in (0, 2, 5):
                time.sleep(delay)
                points = daily_points(session, today)
                if points > 0:
                    break
            else:
                raise CheckinError(f"签到后未查到当日入账，请核实 {CHECKIN_PAGE}")
            outcome = "今日已签到" if repeated else "签到成功"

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
