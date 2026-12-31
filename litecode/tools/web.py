"""Web tool: fetch a page and strip it to readable plain text.

Prefers BeautifulSoup when installed, falls back to a stdlib
HTMLParser, and to urllib when requests is unavailable — so docs
lookup works in a bare environment too.
"""
from __future__ import annotations

from html.parser import HTMLParser

_MAX_CHARS = 15_000
_SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in ("p", "div", "section", "article", "li", "tr", "h1", "h2", "h3", "h4", "br", "pre"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip() + " ")


def _strip_html(html: str) -> str:
    try:
        from bs4 import BeautifulSoup  # optional, nicer output

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
            tag.decompose()
        text = soup.get_text(separator="\n")
    except Exception:
        parser = _TextExtractor()
        try:
            parser.feed(html)
        except Exception:
            return html[:_MAX_CHARS]
        text = "".join(parser.parts)
    lines = [ln.strip() for ln in text.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    return cleaned[:_MAX_CHARS]


def fetch_url(url: str, timeout: int = 15) -> str:
    """Fetch ``url`` and return cleaned text (or an ERROR string)."""
    if not url.startswith(("http://", "https://")):
        return f"ERROR: url must start with http:// or https://: {url}"
    headers = {"User-Agent": "Mozilla/5.0 (LiteCode; docs lookup)"}
    try:
        try:
            import requests  # optional

            resp = requests.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return _strip_html(resp.text)
        except ImportError:
            import urllib.request

            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                html = resp.read().decode("utf-8", errors="replace")
            return _strip_html(html)
    except Exception as exc:
        return f"ERROR: fetch failed for {url}: {type(exc).__name__}: {exc}"


def get_tool_definitions() -> list[dict]:
    return [{"type": "function", "function": {
        "name": "fetch_url",
        "description": "Fetch a web page/documentation and return cleaned plain text.",
        "parameters": {"type": "object",
                       "properties": {"url": {"type": "string"}},
                       "required": ["url"]}}}]
