import os
import re
import struct
import zipfile
import zlib
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path
from xml.etree import ElementTree


SUMMARY = "프로젝트정리.md"
SECTIONS = ("목적", "기간", "본인 역할", "직접 수행한 일", "팀 수행 사항", "산출물", "확인된 결과", "근거 위치", "추가 확인 사항")
TEXT = {".txt", ".md", ".csv", ".tsv", ".json", ".log"}
IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
MEDIA = {".mp4", ".mov", ".avi", ".webm"}
SUPPORTED = TEXT | IMAGES | {".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".hwp", ".html", ".htm"}
REPARSE = 0x400


def is_reparse(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & REPARSE)


def project_dir(root, folder):
    relative = Path(folder)
    if (relative.is_absolute() or relative.drive or len(relative.parts) != 2
            or relative.parts[0].casefold() != "project" or relative.name in (".", "..")
            or re.search(r'[<>:"|?*\x00-\x1f]', relative.name)
            or os.path.isreserved(relative.name)):
        raise ValueError("프로젝트 폴더는 Project 아래의 한 단계여야 합니다")
    base = root / "Project"
    path = base / relative.name
    if is_reparse(base) or (path.exists() and is_reparse(path)):
        raise ValueError("링크나 연결로 지정된 프로젝트 폴더는 열 수 없습니다")
    return path


def archive(path):
    target = path / SUMMARY
    if target.is_symlink() or (target.exists() and is_reparse(target)):
        raise ValueError("대표 정리본의 경로를 확인하세요")
    return target.read_bytes().decode("utf-8-sig") if target.exists() else ""


def sections(content):
    starts = list(re.finditer(r"^##[ \t]+([^\r\n]+)\r?$", content, re.MULTILINE))
    return {match[1].strip(): (match.end(), starts[i + 1].start() if i+1 < len(starts) else len(content))
            for i, match in enumerate(starts)}


def section_value(content, key):
    span = sections(content).get(key)
    return content[slice(*span)].strip() if span else ""


def section_baseline(content, key):
    value = section_value(content, key)
    return "" if value == "[확인 필요] 미확인" else value


def update_archive(content, project, changes):
    if not content:
        name = " ".join(project["name"].splitlines())
        content = f"# {name}\n\n프로젝트 ID · {project['id']}\n"
    for key in SECTIONS:
        spans = sections(content)
        if key not in spans:
            content = content.rstrip() + f"\n\n## {key}\n\n[확인 필요] 미확인\n"
        if key in changes:
            begin, end = sections(content)[key]
            content = content[:begin] + "\n\n" + changes[key].strip() + "\n\n" + content[end:]
    return content.rstrip() + "\n"


def inventory(folder):
    files = {}
    if not folder.is_dir():
        return files
    for current, nested, names in os.walk(folder, followlinks=False):
        directory = Path(current)
        nested[:] = sorted(n for n in nested if not n.startswith(".") and not is_reparse(directory / n))
        for name in sorted(names):
            file = directory / name
            if name == SUMMARY or name.startswith(".") or is_reparse(file):
                continue
            if file.suffix.lower() in SUPPORTED | MEDIA:
                files[file.relative_to(folder).as_posix()] = file
    return files


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.text.append(data.strip())


def decoded(path):
    with path.open("rb") as stream:
        value = stream.read(100_000)
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return value.decode(encoding)
        except UnicodeDecodeError:
            pass
    return value.decode("utf-8", errors="replace")


def office(path):
    with zipfile.ZipFile(path) as bundle:
        if path.suffix.lower() == ".docx":
            parts = ["word/document.xml"]
        else:
            parts = sorted((name for name in bundle.namelist() if re.fullmatch(r"ppt/slides/slide\d+.xml", name)),
                           key=lambda name: int(re.search(r"(\d+)\.xml", name)[1]))[:24]
        total = []
        for name in parts:
            if bundle.getinfo(name).file_size > 5_000_000:
                continue
            element = ElementTree.fromstring(bundle.read(name))
            text = " ".join(node.text for node in element.iter() if node.tag.endswith("}t") and node.text)
            total.append(f"{name} | {text}")
        return "\n".join(total)


def hwp(path):
    import olefile

    parts = []
    with olefile.OleFileIO(path) as document:
        header = document.openstream("FileHeader").read(40)
        if not header.startswith(b"HWP Document File") or len(header) < 40:
            raise ValueError("HWP5 헤더")
        properties = struct.unpack_from("<I", header, 36)[0]
        if properties & 6:
            raise ValueError("보호된 HWP")
        streams = sorted((item for item in document.listdir() if item[0] == "BodyText"),
                         key=lambda item: int(item[1].removeprefix("Section")))[:12]
        for item in streams:
            data = document.openstream(item).read(2_000_000)
            if properties & 1:
                data = zlib.decompressobj(-15).decompress(data, 5_000_000)
            position = 0
            lines = []
            while position + 4 <= len(data):
                raw = struct.unpack_from("<I", data, position)[0]
                position += 4
                size = raw >> 20
                if size == 0xFFF:
                    if position + 4 > len(data):
                        break
                    size = struct.unpack_from("<I", data, position)[0]
                    position += 4
                if raw & 0x3ff == 67:
                    line = data[position:position + size].decode("utf-16-le", errors="replace")
                    lines.append("".join(char for char in line if char.isprintable() or char.isspace()))
                position += size
            parts.append(f"{item[1]} | " + "\n".join(lines))
    return "\n".join(parts)


def extract(path):
    ext = path.suffix.lower()
    if ext in TEXT:
        return decoded(path)
    if ext in {".htm", ".html"}:
        parser = PageText()
        parser.feed(decoded(path))
        return "\n".join(parser.text)
    if ext in {".docx", ".pptx"}:
        return office(path)
    if ext == ".pdf":
        from pypdf import PdfReader

        return "\n".join(f"{i}쪽 | {page.extract_text() or ''}"
                         for i, page in enumerate(islice(PdfReader(path).pages, 16), 1))
    if ext == ".xlsx":
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            return "\n".join(f"{sheet.title}!{index} | " + " | ".join(str(v) if v is not None else "" for v in row)
                             for sheet in book.worksheets[:10]
                             for index, row in enumerate(sheet.iter_rows(max_row=35, max_col=16, values_only=True), 1)
                             if any(v is not None for v in row))
        finally:
            book.close()
    if ext == ".xls":
        import xlrd

        with xlrd.open_workbook(str(path), on_demand=True) as book:
            return "\n".join(f"{sheet.name}!{index+1} | " + " | ".join(map(str, sheet.row_values(index)[:16]))
                             for sheet in book.sheets()[:10] for index in range(min(sheet.nrows, 35)))
    if ext == ".hwp":
        return hwp(path)
    return ""
