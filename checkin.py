import os

import requests
from pypushdeer import PushDeer


ORIGIN = "https://glados.space"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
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


def check_account(cookie):
    with requests.Session() as session:
        session.headers.update({
            "Cookie": cookie, "User-Agent": USER_AGENT,
            "Origin": ORIGIN, "Referer": f"{ORIGIN}/console/checkin",
        })
        result = request_json(session, "POST", "checkin", json={"token": "glados.one"})
        status = request_json(session, "GET", "status")

    data = status.get("data")
    if not isinstance(data, dict) or not data:
        raise CheckinError(
            f"status: missing data ({diagnostic(status)}); checkin: {diagnostic(result)}. "
            "Check COOKIES and User-Agent."
        )
    message = str(result.get("message", "")).strip()
    if message.startswith("Checkin! Got"):
        outcome = "签到成功"
    elif message.startswith(("Checkin Repeats!", "Today's observation logged")):
        outcome = "今日已签到"
    else:
        raise CheckinError(f"checkin: unrecognized result ({diagnostic(result)})")

    try:
        days = f"{int(float(data.get('leftDays')))} 天"
    except (ValueError, TypeError, OverflowError):
        days = "未知"
    points = result.get("points", 0)
    details = f"{data.get('email', '')} | {outcome} | P: {points} | 剩余: {days}"
    return outcome, details


def main():
    cookies = [c.strip() for c in os.getenv("COOKIES", "").split("&") if c.strip()]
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
    pushkey = os.getenv("SENDKEY")
    if pushkey:
        try:
            PushDeer(pushkey=pushkey).send_text(title, desp="\n".join(details))
        except Exception as exc:
            raise SystemExit(f"PushDeer: {type(exc).__name__}") from None
    return 1 if counts["签到失败"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
