"""Log API endpoints."""
import asyncio
from collections import deque
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, Response

from module.api.middleware.auth import get_current_user
from module.conf import LOG_PATH, rotated_logs

router = APIRouter(prefix="/log", tags=["log"])


PAGE_LINES = 100


def _last_lines(path: Path, count: int) -> list[str]:
    # A crash may cut a line inside a character: "replace" keeps the page readable.
    with open(path, encoding="utf-8", errors="replace") as f:
        return list(deque(f, maxlen=count))


def _read_last_100_lines() -> str:
    lines = _last_lines(LOG_PATH, PAGE_LINES)
    previous = rotated_logs(LOG_PATH)[0]
    if len(lines) < PAGE_LINES and previous.exists():
        lines = _last_lines(previous, PAGE_LINES - len(lines)) + lines
    return "".join(lines)


def _clear() -> None:
    LOG_PATH.write_text("")
    for path in rotated_logs(LOG_PATH):
        path.unlink(missing_ok=True)


@router.get("", response_class=Response, dependencies=[Depends(get_current_user)])
async def get_log():
    if LOG_PATH.exists():
        content = await asyncio.to_thread(_read_last_100_lines)
        return Response(content, media_type="text/plain")
    else:
        return Response("Log file not found", status_code=404)


@router.delete("/clear", dependencies=[Depends(get_current_user)])
async def clear_log():
    if LOG_PATH.exists():
        await asyncio.to_thread(_clear)
        return JSONResponse(
            status_code=200,
            content={"msg_en": "Log cleared successfully.", "msg_zh": "日志清除成功。"},
        )
    else:
        return JSONResponse(
            status_code=404,
            content={"msg_en": "Log file not found.", "msg_zh": "日志文件未找到。"},
        )
