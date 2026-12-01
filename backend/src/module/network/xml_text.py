"""The text of an XML document fetched over HTTP, decoded from its bytes.

httpx decodes ``response.text`` as UTF-8 when ``Content-Type`` names no
charset, which garbles a Big5 or GB18030 feed and breaks a UTF-16 one. The
bytes are decoded here the way an XML reader would: a byte order mark
first, then the HTTP charset, then the encoding the XML declaration names,
then UTF-8. The parser reads the decoded ``str`` as UTF-8 whatever its
declaration says, so the declaration can stay as it is.
"""

import codecs
import re
from email.message import Message
from typing import Optional

_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_DECLARATION = re.compile(rb"""^\s*<\?xml[^>]*?\bencoding\s*=\s*["']([A-Za-z0-9._:-]+)["']""")
_WIDE_START = (
    (b"<\x00?\x00", "utf-16-le"),
    (b"\x00<\x00?", "utf-16-be"),
)


def _known(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    try:
        return codecs.lookup(name.strip()).name
    except LookupError:
        return None


def _http_charset(content_type: Optional[str]) -> Optional[str]:
    if not content_type:
        return None
    message = Message()
    message["content-type"] = content_type
    return _known(message.get_param("charset"))


def _declared(content: bytes) -> Optional[str]:
    for start, encoding in _WIDE_START:
        if content.startswith(start):
            head = content[:400].decode(encoding, errors="ignore").encode("ascii", errors="ignore")
            break
    else:
        head = content[:400]
    match = _DECLARATION.match(head)
    return _known(match.group(1).decode("ascii")) if match else None


def decode_xml(content: bytes, content_type: Optional[str] = None) -> str:
    """``content`` as text: BOM, HTTP charset, XML declaration, then UTF-8."""
    for bom, encoding in _BOMS:
        if content.startswith(bom):
            return content[len(bom):].decode(encoding, errors="replace")
    for encoding in (_http_charset(content_type), _declared(content)):
        if encoding is None:
            continue
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")
