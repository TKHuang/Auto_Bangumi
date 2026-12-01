import logging
import time

import httpx

from module.conf import settings

from .proxy import proxy_url

logger = logging.getLogger(__name__)


class RequestURL:
    def __init__(self):
        self.header = {"user-agent": "Mozilla/5.0", "Accept": "application/xml"}

    def get_url(self, url, retry=3):
        try_time = 0
        while True:
            try:
                req = self.session.get(url=url, headers=self.header, timeout=5)
                logger.debug(f"[Network] Successfully connected to {url}. Status: {req.status_code}")
                req.raise_for_status()
                return req
            except httpx.HTTPError:
                logger.debug(
                    f"[Network] Cannot connect to {url}. Wait for 5 seconds."
                )
                try_time += 1
                if try_time >= retry:
                    break
                time.sleep(5)
            except Exception as e:
                logger.debug(e)
                break
        logger.error(f"[Network] Unable to connect to {url}, Please check your network settings")
        return None

    def __enter__(self):
        self.session = httpx.Client(
            proxy=proxy_url(settings.proxy), follow_redirects=True
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.session.close()
