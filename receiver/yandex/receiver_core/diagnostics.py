"""События журнала и безопасное представление ошибок."""

import json


class ReceiverError(Exception):
    """Known failure whose short description is safe to log."""


def report(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def error_summary(error):
    from google.auth.exceptions import RefreshError
    from googleapiclient.errors import HttpError

    details = {"error_type": type(error).__name__}
    if isinstance(error, HttpError):
        details["http_status"] = error.resp.status
    elif isinstance(error, RefreshError):
        known_codes = {
            "access_denied", "admin_policy_enforced", "deleted_client", "invalid_client",
            "invalid_grant", "invalid_request", "invalid_scope", "org_internal",
            "rate_limit_exceeded", "server_error", "temporarily_unavailable", "unauthorized_client",
        }
        code = next((arg.get("error") for arg in error.args if isinstance(arg, dict)), None)
        if code is None and error.args and isinstance(error.args[0], str):
            code = error.args[0].partition(":")[0].strip()
        details["oauth_error"] = code if isinstance(code, str) and code in known_codes else "unknown"
    elif isinstance(error, ReceiverError):
        details["detail"] = str(error)
    elif type(getattr(error, "code", None)) is int:
        details["error_code"] = error.code
    return details
