"""게시글 첨부파일(공고문) 텍스트 추출 — hwp·hwpx·pdf.

교내 [홍보] 장학 글은 본문이 비어 있고 공고문이 첨부로만 올라온다(2026-12 장학공지 40건 중
첨부 hwp 15·pdf 15·doc 5). 본문만 읽으면 마감·자격이 통째로 빠진다.
olefile·pypdf가 없으면 그 형식만 건너뛴다(워크플로에서 pip로 설치).
"""
import io
import re
import struct
import urllib.parse
import urllib.request
import zipfile
import zlib

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131 Safari/537.36"
MAX_BYTES = 8 * 1024 * 1024
# 공고 내용이 든 첨부를 먼저 읽는다. 동의서·신청서 양식은 자격·기간이 없다.
GOOD_NAME = re.compile(r"공고|모집|안내|요강|선발|계획")
SKIP_NAME = re.compile(r"동의서|서약서|추천서|자기소개|양식|신청서|확인서|증명")


def hwp_text(data):
    import olefile
    ole = olefile.OleFileIO(io.BytesIO(data))
    header = ole.openstream("FileHeader").read()
    compressed = bool(struct.unpack("<I", header[36:40])[0] & 1)
    out = []
    sections = sorted((s for s in ole.listdir() if s[0] == "BodyText"), key=lambda s: int(s[1][7:] or 0))
    for sec in sections:
        raw = ole.openstream(sec).read()
        if compressed:
            raw = zlib.decompress(raw, -15)
        i = 0
        while i + 4 <= len(raw):
            h = struct.unpack("<I", raw[i:i + 4])[0]
            tag, size = h & 0x3FF, (h >> 20) & 0xFFF
            i += 4
            if size == 0xFFF:
                size = struct.unpack("<I", raw[i:i + 4])[0]
                i += 4
            if tag == 67:  # HWPTAG_PARA_TEXT
                out.append(para_text(raw[i:i + size]))
            i += size
    return "\n".join(t for t in out if t.strip())


def para_text(b):
    chars, j = [], 0
    n = len(b) // 2
    while j < n:
        c = struct.unpack("<H", b[2 * j:2 * j + 2])[0]
        if c >= 32:
            chars.append(chr(c))
            j += 1
        elif c in (0, 10, 13) or 24 <= c <= 31:  # 한 글자짜리 제어문자
            chars.append("\n" if c in (10, 13) else "")
            j += 1
        else:  # 인라인·확장 제어문자는 8글자(16바이트)를 차지한다
            if c == 9:
                chars.append("\t")
            j += 8
    return "".join(chars)


def hwpx_text(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    parts = sorted(n for n in z.namelist() if re.match(r"Contents/section\d+\.xml", n))
    return "\n".join(re.sub(r"<[^>]+>", " ", re.sub(r"</hp:p>", "\n", z.read(p).decode("utf-8", "ignore")))
                     for p in parts)


def pdf_text(data):
    from pypdf import PdfReader
    r = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in r.pages[:6])


def file_text(name, data):
    ext = name.rsplit(".", 1)[-1].lower()
    if data[:4] == b"PK\x03\x04" and ext in ("hwpx", "hwp"):
        return hwpx_text(data)
    if ext == "hwp":
        return hwp_text(data)
    if ext == "pdf":
        return pdf_text(data)
    return ""


def dgu_attachments(detail_html, base):
    """동국대 CMS 글의 첨부 [(파일명, URL)]. downGO('이름','/files/...','실제이름')."""
    out = []
    for nm, path, real in re.findall(r"downGO\('([^']+)','([^']+)','([^']+)'\)", detail_html):
        url = (f"{base}/cmmn/fileDown.do?filename={urllib.parse.quote(nm)}"
               f"&filepath={path}&filerealname={real}")
        out.append((nm, url))
    return out


def notice_text(detail_html, base, limit=2):
    """공고문으로 보이는 첨부를 limit개까지 읽어 텍스트를 합친다. 실패는 조용히 건너뛴다."""
    files = [(n, u) for n, u in dgu_attachments(detail_html, base)
             if n.rsplit(".", 1)[-1].lower() in ("hwp", "hwpx", "pdf") and not SKIP_NAME.search(n)]
    files.sort(key=lambda f: 0 if GOOD_NAME.search(f[0]) else 1)
    texts = []
    for name, url in files[:limit]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            data = urllib.request.urlopen(req, timeout=40).read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                continue
            t = file_text(name, data)
            if t.strip():
                # pypdf가 공백을 NUL로 내보내는 파일이 있다(용운장학 공고) — 날짜 정규식이 깨지지 않게 바꾼다
                texts.append(re.sub(r"[ \t\xa0\x00\u3000]+", " ", t))
        except Exception:
            continue
    return "\n".join(texts)
