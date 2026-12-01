"""The proxy URL every outgoing HTTP client uses.

``settings.proxy`` names one proxy for the whole app. Each httpx client
takes it as its own ``proxy=`` argument, so turning the proxy off takes
effect on the next client and nothing process-wide is patched.
"""

import ipaddress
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
    return f"{scheme}://{auth}{url_host(proxy.host)}:{proxy.port}"


def url_host(host: str) -> str:
    """``host`` as the host part of a URL authority: a bare IPv6 address
    (``::1``, ``fe80::1%eth0``) goes in brackets, its zone id escaped as
    ``%25`` (RFC 6874); a name, an IPv4 address or a bracketed host stays."""
    host = host.strip()
    if host.startswith("[") or ":" not in host:
        return host
    address, _, zone = host.partition("%")
    try:
        ipaddress.IPv6Address(address)
    except ValueError:
        return host
    return f"[{address}%25{quote(zone, safe='')}]" if zone else f"[{address}]"
