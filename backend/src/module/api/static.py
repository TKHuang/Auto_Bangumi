"""Static files the app serves itself: posters, their thumbnails and the
built WebUI, each with the Cache-Control its name allows."""

import mimetypes
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from module.utils import poster_thumbs

# File names that change whenever their content does (hashed build assets,
# posters named by an md5 of their bytes) never need revalidating.
IMMUTABLE = "public, max-age=31536000, immutable"
ONE_DAY = "public, max-age=86400"
# The entry page and the service worker must be revalidated on every load,
# so a new build (and the self-unregistering sw.js) reaches the browser.
NO_CACHE = "no-cache"
_REVALIDATED = frozenset({"index.html", "sw.js"})


class CachedStaticFiles(StaticFiles):
    """StaticFiles that sends ``cache_control`` with every file it serves."""

    def __init__(self, *args, cache_control: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.cache_control = cache_control

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = self.cache_control
        return response


def mount_posters(app: FastAPI) -> None:
    """``/posters/thumb/{name}`` (a WebP thumbnail, made on first request)
    and ``/posters/{name}``. The thumbnail route is added first so the mount
    does not take its paths."""
    os.makedirs(poster_thumbs.POSTERS_DIR, exist_ok=True)

    @app.get("/posters/thumb/{filename}", include_in_schema=False)
    async def poster_thumbnail(filename: str):
        if not poster_thumbs.is_poster_name(filename):
            raise HTTPException(status_code=404)
        served = await poster_thumbs.serve_thumbnail(filename)
        if served is None:
            raise HTTPException(status_code=404)
        media_type = (
            "image/webp"
            if served.is_thumbnail
            else mimetypes.guess_type(filename)[0] or "application/octet-stream"
        )
        return FileResponse(
            served.path,
            media_type=media_type,
            headers={"Cache-Control": IMMUTABLE if served.final else NO_CACHE},
        )

    app.mount(
        "/posters",
        CachedStaticFiles(directory=poster_thumbs.POSTERS_DIR, cache_control=IMMUTABLE),
        name="posters",
    )


def mount_webui(app: FastAPI, dist: str = "dist") -> None:
    """The built WebUI: hashed assets, images, top-level files, and
    index.html for every other path (client-side routes)."""
    if os.path.isdir(f"{dist}/assets"):
        app.mount(
            "/assets",
            CachedStaticFiles(directory=f"{dist}/assets", cache_control=IMMUTABLE),
            name="assets",
        )
    if os.path.isdir(f"{dist}/images"):
        app.mount(
            "/images",
            CachedStaticFiles(directory=f"{dist}/images", cache_control=ONE_DAY),
            name="images",
        )
    if not os.path.isdir(dist):
        return
    templates = Jinja2Templates(directory=dist)
    top_level_files = frozenset(entry.name for entry in os.scandir(dist) if entry.is_file())

    @app.get("/{path:path}")
    def html(request: Request, path: str):
        if path in top_level_files:
            headers = {"Cache-Control": NO_CACHE} if path in _REVALIDATED else None
            return FileResponse(f"{dist}/{path}", headers=headers)
        response = templates.TemplateResponse(request=request, name="index.html")
        response.headers["Cache-Control"] = NO_CACHE
        return response
