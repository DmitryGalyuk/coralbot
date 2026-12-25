import json
import logging
import random
import re
import time

import requests

DEFAULT_APPLICATION_TOKEN = "1ec82603-8332-6dd2-9af6-4309c012a93e"
ACCEPT_LANGUAGE = "en-GB,en-US;q=0.9,en;q=0.8,ru;q=0.7"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504}
LEADING_SCRIPT_RE = re.compile(
    r"^\s*(?:<script\b[^>]*>.*?</script>\s*)+",
    re.IGNORECASE | re.DOTALL,
)


def parse_json_loose(text: str):
    cleaned = LEADING_SCRIPT_RE.sub("", text).lstrip()
    return json.loads(cleaned)


def normalize_month(period: str) -> str:
    value = period.strip()
    if re.fullmatch(r"\d{6}", value):
        return f"{value[:4]}-{value[4:]}"
    if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        return value
    raise ValueError(f"Unsupported report period format: {period!r} (expected YYYY-MM or YYYYMM)")


def _request_with_retry(session, method, url, *, timeout, max_attempts=5, **kwargs):
    for attempt in range(1, max_attempts + 1):
        try:
            response = session.request(method, url, timeout=timeout, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as error:
            if attempt == max_attempts:
                raise
            delay = min(2**attempt, 8) + random.uniform(0.0, 0.4)
            logging.warning(
                "Coral request attempt %d/%d failed (%s); retrying in %.1fs",
                attempt,
                max_attempts,
                type(error).__name__,
                delay,
            )
            time.sleep(delay)
            continue

        if response.status_code in RETRYABLE_STATUSES and attempt < max_attempts:
            delay = min(2**attempt, 8) + random.uniform(0.0, 0.4)
            logging.warning(
                "Coral request attempt %d/%d returned HTTP %d; retrying in %.1fs",
                attempt,
                max_attempts,
                response.status_code,
                delay,
            )
            time.sleep(delay)
            continue

        response.raise_for_status()
        return response


def _api_headers(origin: str, accept: str, content_type: str | None = None, bearer: str | None = None):
    headers = {
        "Accept": accept,
        "Accept-Language": ACCEPT_LANGUAGE,
        "Origin": origin,
        "Referer": f"{origin}/",
        "User-Agent": USER_AGENT,
    }
    if content_type:
        headers["Content-Type"] = content_type
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    return headers


def download_json_report(
    login: str,
    password: str,
    lang: str,
    reporttype: str,
    period: str,
    *,
    origin: str | None = None,
    country: str | None = None,
    application_token: str | None = None,
    timeout: int = 120,
) -> bytes:
    """Authenticate via proxyCC4 and download the structure report as UTF-8 JSON bytes."""
    base_origin = (origin or f"https://{lang}.coral.club").rstrip("/")
    api_country = (country or lang).upper()
    app_token = application_token or DEFAULT_APPLICATION_TOKEN
    month = normalize_month(period)

    with requests.Session() as session:
        # 1. Warm up PHP session cookies
        _request_with_retry(
            session,
            "GET",
            f"{base_origin}/",
            timeout=30,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": ACCEPT_LANGUAGE,
                "User-Agent": USER_AGENT,
            },
        )

        # 2. Authenticate session
        login_resp = _request_with_retry(
            session,
            "POST",
            f"{base_origin}/ajax/modalAuth.php",
            timeout=30,
            max_attempts=2,
            data=json.dumps({"login": login, "password": password}, separators=(",", ":")),
            headers=_api_headers(base_origin, "application/json, text/plain, */*", "application/json"),
        )
        login_payload = parse_json_loose(login_resp.text)
        if isinstance(login_payload, dict) and login_payload.get("TYPE") == "ERROR":
            raise RuntimeError(
                f"Login rejected by modalAuth.php (ERROR_TYPE={login_payload.get('ERROR_TYPE', 'UNKNOWN')})"
            )
        if not isinstance(login_payload, dict) or login_payload.get("ACTION") != "reload":
            raise RuntimeError("Unexpected modalAuth.php response without ACTION=reload")

        # 3. Exchange cookies for short-lived Bearer JWT
        auth_resp = _request_with_retry(
            session,
            "POST",
            f"{base_origin}/restApi/proxyCC4/auth/session",
            timeout=30,
            data=json.dumps(
                {
                    "language": lang,
                    "applicationToken": app_token,
                    "country": api_country,
                },
                separators=(",", ":"),
            ),
            headers=_api_headers(base_origin, "*/*", "application/json;charset=UTF-8"),
        )
        auth_payload = parse_json_loose(auth_resp.text)
        token = ((auth_payload or {}).get("data") or {}).get("access_token")
        if not (auth_payload or {}).get("success") or not token:
            raise RuntimeError("auth/session response missing success=true or access_token")

        # 4. Fetch JSON report
        report_resp = _request_with_retry(
            session,
            "GET",
            f"{base_origin}/restApi/proxyCC4/personal-new/structure/reports",
            timeout=timeout,
            params={"language": lang, "month": month, "type": reporttype},
            headers=_api_headers(base_origin, "*/*", bearer=token),
        )
        payload = parse_json_loose(report_resp.text)

    if not isinstance(payload, dict) or not payload.get("success"):
        raise RuntimeError("Coral API report response did not return success=true")

    data = payload.get("data") or {}
    structure = data.get("structure")
    if not isinstance(structure, list) or not structure:
        raise RuntimeError("Coral API returned an empty or invalid structure list")

    report_meta = data.get("reportData") or {}
    actual_month = report_meta.get("month")
    logging.info(
        "Downloaded JSON report: type=%s rows=%d gen_dir=%s requested_month=%s report_month=%s report_date=%s",
        reporttype,
        len(structure),
        report_meta.get("genNumberDir"),
        month,
        actual_month,
        report_meta.get("date"),
    )

    if actual_month and actual_month != month:
        logging.warning(
            "Requested month %s, but Coral API returned reportData.month=%s",
            month,
            actual_month,
        )

    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# Старую функцию download_file(...) можно оставить ниже как временный fallback на REPORT_FORMAT=xlsx
