import html
import http.client
import io
import ipaddress
import re
import socket
import time
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from .storage import now


MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 9000
MAX_PAGES = 12
TEXT_SUFFIXES = {".txt", ".md", ".csv"}
ATTACHMENTS = TEXT_SUFFIXES | {".pdf", ".docx"}


class EvidenceError(ValueError):
    pass


class PageText(HTMLParser):
    hidden = {"script", "style", "head", "noscript", "nav", "footer", "svg", "template"}
    blocks = {"p", "li", "br", "div", "tr", "section", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.stack.append(tag)
        elif not self.stack and tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        elif not self.stack and tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.stack and data.strip():
            self.parts.append(re.sub(r"[^\S\n]+", " ", data.strip()) + " ")


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        records = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(item[4][0] for item in records))
        if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
            raise EvidenceError("공개 인터넷 주소만 읽을 수 있습니다")
        deadline = time.monotonic() + self.timeout
        for addr in addresses[:4]:
            try:
                raw = socket.create_connection((addr, self.port), timeout=max(0.2, deadline - time.monotonic()))
            except OSError:
                continue
            try:
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            except BaseException:
                raw.close()
                raise
            return
        raise EvidenceError("공개 서버에 연결하지 못했습니다")


def fetch(url, token=None):
    if len(url) > 4000:
        raise EvidenceError("주소 길이 제한을 초과했습니다")
    for _ in range(4):
        u = urlsplit(url)
        if u.scheme != "https" or not u.hostname or u.username or u.password or u.port not in (None, 443):
            raise EvidenceError("로그인 정보가 없는 HTTPS 주소만 읽을 수 있습니다")
        if token and u.hostname != "files.slack.com":
            raise EvidenceError("Slack 첨부 다운로드 주소를 확인할 수 없습니다")
        conn = PublicHTTPS(u.hostname, timeout=8)
        headers = {"User-Agent": "PositionAnalyst/1.0", "Accept": "text/html,text/plain,application/pdf,*/*"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            target = (u.path or "/") + ("?" + u.query if u.query else "")
            conn.request("GET", target, headers=headers)
            response = conn.getresponse()
            if response.status in {301, 302, 303, 307, 308} and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                if token and urlsplit(url).hostname != "files.slack.com":
                    token = None
                continue
            if response.status != 200:
                raise EvidenceError(f"서버 응답 HTTP {response.status}")
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise EvidenceError("5 MiB 읽기 제한을 초과했습니다")
            return body, response.headers.get_content_type(), response.headers.get_content_charset()
        finally:
            conn.close()
    raise EvidenceError("주소 이동 횟수 제한을 초과했습니다")


def decode(body, charset=None):
    for candidate in dict.fromkeys([charset, "utf-8-sig", "cp949"]):
        if candidate:
            try:
                value = body.decode(candidate)
            except (LookupError, UnicodeError):
                continue
            if "\0" not in value:
                return value
    raise EvidenceError("텍스트 인코딩을 확인할 수 없습니다")


def extract(body, suffix, charset=None):
    if suffix in TEXT_SUFFIXES:
        return decode(body, charset), "텍스트 본문"
    if suffix == ".html":
        parser = PageText()
        parser.feed(decode(body, charset))
        return "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip()), "정적 HTML 본문"
    if suffix == ".pdf":
        from pypdf import PdfReader

        pdf = PdfReader(io.BytesIO(body))
        if pdf.is_encrypted:
            raise EvidenceError("암호화 PDF입니다")
        limit = min(len(pdf.pages), MAX_PAGES)
        pages = [(i + 1, pdf.pages[i].extract_text() or "") for i in range(limit)]
        readable = [(i, text.strip()) for i, text in pages if text.strip()]
        if not readable:
            raise EvidenceError("PDF에서 추출 가능한 텍스트가 없습니다")
        return "\n\n".join(f"[쪽 {i}]\n{text}" for i, text in readable), (
            f"PDF {len(pdf.pages)}쪽 중 앞 {limit}쪽 검사, 텍스트 추출 {', '.join(str(i) for i, _ in readable)}쪽")
    if suffix == ".docx":
        with zipfile.ZipFile(io.BytesIO(body)) as doc:
            entry = doc.getinfo("word/document.xml")
            if entry.file_size > MAX_BYTES:
                raise EvidenceError("Word 본문 읽기 제한을 초과했습니다")
            tree = ElementTree.fromstring(doc.read(entry))
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        lines = ["".join(t.text or "" for t in p.iter(ns + "t")) for p in tree.iter(ns + "p")]
        return "\n".join(f"[문단 {i}] {line}" for i, line in enumerate(lines, 1) if line.strip()), "Word 본문 문단·표의 텍스트"
    raise EvidenceError("지원하는 텍스트 형식이 아닙니다")


def evidence(source, text, scope):
    text = text.strip()
    if not text:
        raise EvidenceError("읽을 수 있는 본문이 비어 있습니다")
    if len(text) > MAX_TEXT:
        scope += f" · 처음 {MAX_TEXT}자"
    return {"source": source, "range": scope, "text": text[:MAX_TEXT], "checked_at": now()}


def collect(text, file_ids, slack, token):
    results = []
    for file_id in file_ids[:3]:
        source = f"Slack 첨부 {file_id}"
        try:
            info = slack.files_info(file=file_id)["file"]
            if info.get("name"):
                source = str(info["name"])
            suffix = Path(source).suffix.lower()
            if suffix not in ATTACHMENTS or info.get("is_external"):
                raise EvidenceError("본문을 읽을 수 있는 TXT, MD, CSV, DOCX, 텍스트 PDF 첨부가 필요합니다")
            if (info.get("size") or 0) > MAX_BYTES:
                raise EvidenceError("5 MiB 읽기 제한을 초과했습니다")
            url = info.get("url_private_download") or info.get("url_private")
            if not url:
                raise EvidenceError("비공개 첨부 다운로드 주소에 접근할 수 없습니다")
            body, _, charset = fetch(url, token)
            value, scope = extract(body, suffix, charset)
            results.append({**evidence(source, value, scope), "file_id": file_id})
        except Exception as error:
            reason = str(error) if isinstance(error, EvidenceError) else type(error).__name__
            results.append({"source": source, "file_id": file_id, "unavailable": reason})
    urls = list(dict.fromkeys(html.unescape(url).rstrip(".,;!?)\u3002")
                              for url in re.findall(r"https?://[^\s<>|]+", text)))
    for url in urls[:3]:
        try:
            body, mime, charset = fetch(url)
            suffix = {"text/html": ".html", "application/xhtml+xml": ".html", "application/pdf": ".pdf",
                      "text/plain": ".txt", "text/markdown": ".md", "text/csv": ".csv"}.get(mime)
            if not suffix:
                raise EvidenceError("정적 HTML, 텍스트, PDF 링크를 읽을 수 있습니다")
            value, scope = extract(body, suffix, charset)
            results.append(evidence(url, value, scope))
        except Exception as error:
            reason = str(error) if isinstance(error, EvidenceError) else type(error).__name__
            results.append({"source": url, "unavailable": reason})
    if len(file_ids) > 3 or len(urls) > 3:
        results.append({"source": "추가 링크·첨부", "unavailable": "한 메시지에서 링크와 첨부를 각각 처음 3개까지 확인"})
    return results
