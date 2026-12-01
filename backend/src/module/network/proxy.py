"""The proxy URL every outgoing HTTP client uses.

``settings.proxy`` names one proxy for the whole app. Each httpx client
takes it as its own ``proxy=`` argument, so turning the proxy off takes
effect on the next client and nothing process-wide is patched.
"""

import logging
from urllib.parse import quote

from module.conf.models import Proxy

logger = logging.getLogger(__name__)


def proxy_url(proxy: Proxy) -> str | None:
    """The httpx proxy URL for ``proxy``, or None when it is off or unusable."""
    if not proxy.enable:
        return None
    if "http" in proxy.type:
        scheme = "http"
    elif proxy.type == "socks5":
        # socks5h: the proxy resolves host names, as PySocks' rdns=True did.
        scheme = "socks5h"
    else:
        logger.error(f"[Network] Unsupported proxy type: {proxy.type}")
        return None
    auth = ""
    if proxy.username:
        auth = f"{quote(proxy.username, safe='')}:{quote(proxy.password, safe='')}@"
    return f"{scheme}://{auth}{proxy.host}:{proxy.port}"
