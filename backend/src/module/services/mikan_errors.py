"""The error every Mikan route answers with, and the mapping from the
account client's error codes.

Mikan login problems answer 409, never 401: the WebUI treats a 401 as its
own session ending and logs the user out of AutoBangumi."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from module.mikan.account_client import (
    AUTH_FAILED,
    INSECURE_SITE,
    LOGIN_REQUIRED,
    SITE_CHANGED,
    UNEXPECTED,
    UNREACHABLE,
    MikanAccountError,
)


@dataclass
class ServiceError(Exception):
    status_code: int
    error_code: str
    msg_en: str
    msg_zh: str
    data: dict[str, Any] = field(default_factory=dict)

    def body(self) -> dict[str, Any]:
        return {
            "status": False,
            "error_code": self.error_code,
            "msg_en": self.msg_en,
            "msg_zh": self.msg_zh,
            **self.data,
        }


_REMOTE = {
    LOGIN_REQUIRED: (409, "Log in to Mikan first.", "请先登录 Mikan。"),
    AUTH_FAILED: (
        409,
        "Mikan rejected the saved password. Log in to Mikan again.",
        "Mikan 拒绝了已保存的密码，请重新登录 Mikan。",
    ),
    SITE_CHANGED: (
        409,
        "The Mikan site in Settings changed since you logged in. Log in to the new site; "
        "your password is not sent there until you do.",
        "设置中的 Mikan 站点已与登录时不同。请登录新站点；在你登录之前，不会把密码发送过去。",
    ),
    INSECURE_SITE: (
        422,
        "The Mikan site must use HTTPS before AutoBangumi sends your password to it.",
        "Mikan 站点必须使用 HTTPS，AutoBangumi 才会发送你的密码。",
    ),
    UNREACHABLE: (502, "Cannot reach Mikan. Nothing was changed.", "无法连接 Mikan，未做任何变更。"),
    UNEXPECTED: (
        502,
        "Mikan gave an unexpected answer. Nothing was changed.",
        "Mikan 返回了无法识别的结果，未做任何变更。",
    ),
}


# A subscription change Mikan did not confirm (no answer, or an answer that
# is not {"success": true}) may still have happened on Mikan.
_SENT = {
    UNREACHABLE: (
        502,
        "Mikan did not answer the change, so it may or may not have happened on Mikan; "
        "nothing local was changed. Check the show on Mikan, then retry.",
        "Mikan 没有回应这次变更，Mikan 那边可能已处理也可能没有；本地没有做任何改动。请在 Mikan 上确认后重试。",
    ),
    UNEXPECTED: (
        502,
        "Mikan did not confirm the change, so it may or may not have happened on Mikan; "
        "nothing local was changed. Check the show on Mikan, then retry.",
        "Mikan 没有确认这次变更，Mikan 那边可能已处理也可能没有；本地没有做任何改动。请在 Mikan 上确认后重试。",
    ),
}


def remote_error(exc: MikanAccountError, *, sent: bool = False, **data: Any) -> ServiceError:
    """The WebUI's answer for a Mikan failure. ``sent``: the request was a
    subscription change, so a missing or unconfirmed answer leaves Mikan's
    side unknown."""
    table = {**_REMOTE, **_SENT} if sent else _REMOTE
    status, en, zh = table.get(exc.code, _REMOTE[UNEXPECTED])
    detail = {"mikan_status": exc.status} if exc.status is not None else {}
    if sent and exc.code in _SENT:
        detail["remote_state"] = "unknown"
    return ServiceError(status, exc.code, en, zh, {**detail, **data})
