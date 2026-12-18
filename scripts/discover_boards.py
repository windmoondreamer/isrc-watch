"""동국대 하위 사이트를 전부 돌아 공모전·해커톤 글이 올라오는 게시판을 찾는다.

watch.py의 교내 공모전 수집은 감시 목록(data/contest_boards.json)을 읽는다. 목록을 사람이
고르면 새로 생긴 게시판·형식이 다른 사이트를 영영 못 본다 — 2026-12-18 사업단(그누보드)
게시판 3곳의 해커톤·아이디어톤을 놓친 게 그 예다. 그래서 목록을 매주 이 스크립트가 다시 만든다.

절차
  1. 씨앗 페이지(본부 메인)와 각 사이트 첫 화면에서 *.dongguk.edu 사이트를 모은다(2단계까지).
  2. 사이트마다 게시판을 찾는다 — 세 형식:
       cms   /article/<코드>/list               (본부·단대·학과 대부분)
       gnu   /<메뉴>/<글번호>                    (사업단 그누보드: dui·rise·dgugrise)
       sw    /board/list.do?id=<코드>            (SW교육원)
  3. 게시판마다 목록 2페이지를 읽어 최근 120일 글 중 공모전 낱말이 든 제목 수를 센다.
  4. 1건 이상이고 최근 글이 120일 안인 게시판을 저장하고, 지난번과 달라진 점을 출력한다.

사용: python scripts/discover_boards.py [--dry-run]
"""
import concurrent.futures as cf
import html
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "contest_boards.json")
SEEDS = ("https://www.dongguk.edu/main", "https://www.dongguk.edu/page/1031")
# 첫 화면 링크로 안 닿지만 공모전이 올라오는 걸 확인한 사이트(2026-12-18 실측)
EXTRA_HOSTS = ("ice", "ise", "cse", "engineer", "iceed", "sw", "intern", "startup",
               "dui", "rise", "dgugrise", "ai", "dee", "semibootcamp")
# 공모전과 무관한 시스템·외부 서비스 — 돌 필요가 없다
SKIP_HOSTS = {"mail", "gw", "eclass", "ndrims", "nportal", "lib", "search", "support", "pure",
              "scholarworks", "mooc", "open", "equips", "dorm", "bmcdorm", "health", "dgumuseum",
              "ipsi", "admission", "counseling", "humanrights", "jeonggak", "ilove", "legacy",
              "ddp", "internship", "withcampus", "mpp", "edulife", "gifted", "interlang"}

CONTEST_RE = re.compile(
    r"공모|경진|해커톤|hackathon|아이디어톤|메이커톤|(?<!마라)(?<!보스)[가-힣A-Za-z]{1,8}(?<!마라)톤(?![가-힣])|챌린지|challenge|"
    r"콘테스트|contest|올림피아드|대회|경연", re.I)
NOT_ENTRY_RE = re.compile(r"결과|시상식|수상|참가번호|심사단|자원봉사|좋은 수업|학술대회|선정 안내")
SCHOLAR_RE = re.compile(r"장학|학자금|생활비\s*지원|등록금\s*지원")
# 인턴·현장실습·교육생 모집 글 — 취업·현장실습 게시판을 감시 목록에 남기려고 센다
CAREER_RE = re.compile(r"인턴|현장실습|일경험|교육생|부트캠프|아카데미|양성\s*과정", re.I)
WINDOW = 120


def get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def safe(url):
    try:
        return get(url)
    except Exception:
        return ""


def text(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def hosts_from(raw):
    return set(re.findall(r"(?:https?:)?//([a-z0-9-]+)\.dongguk\.edu", raw))


def discover_hosts():
    hosts = set(EXTRA_HOSTS)
    for s in SEEDS:
        hosts |= hosts_from(safe(s))
    first = sorted(hosts - SKIP_HOSTS - {"www"})
    with cf.ThreadPoolExecutor(12) as ex:
        for raw in ex.map(lambda h: safe(f"https://{h}.dongguk.edu/"), first):
            hosts |= hosts_from(raw)
    return sorted((hosts - SKIP_HOSTS) | {"www"})


# ---------- 목록 파서 (watch.py와 같은 규칙) ----------
def parse_cms(raw, base, code):
    out = []
    if "td_tit" in raw:
        for tr in re.findall(r"<tr>(.*?)</tr>", raw, re.S):
            tit = re.search(r'<td class="td_tit">(.*?)</td>', tr, re.S)
            seq = re.search(r"goDetail\((\d+)\)", tr) or re.search(r"/detail/(\d+)", tr)
            if tit and seq:
                d = re.search(r"(20\d\d-\d\d-\d\d)", tr)
                out.append((seq.group(1), text(re.sub(r"<img[^>]*>", "", tit.group(1))), d.group(1) if d else ""))
    else:
        hits = list(re.finditer(r"goDetail\((\d+)\)", raw))
        for i, m in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else min(len(raw), m.end() + 2000)
            blk = raw[m.end():end]
            tit = re.search(r'<p class="tit">(.*?)</p>', blk, re.S) or re.search(r"^[^>]*>(.*?)</a>", blk, re.S)
            if tit:
                d = re.search(r"(20\d\d[.-]\d\d[.-]\d\d)", blk)
                out.append((m.group(1), re.sub(r"^(공지|NEW|새글)\s*", "", text(tit.group(1))),
                            d.group(1).replace(".", "-") if d else ""))
    return [{"seq": s, "title": t, "date": d, "url": f"{base}/article/{code}/detail/{s}"} for s, t, d in out if t]


def parse_gnu(raw, base, code):
    out, seen = [], set()
    for m in re.finditer(r'href="(?:https?://[^"/]+)?/%s/(\d+)[^"]*"[^>]*>(.*?)</a>' % re.escape(code), raw, re.S):
        seq, title = m.group(1), text(m.group(2))
        if seq in seen or not title:
            continue
        seen.add(seq)
        d = re.search(r"(20\d\d[.-]\d\d[.-]\d\d)", raw[m.end():m.end() + 900])
        out.append({"seq": seq, "title": title, "date": d.group(1).replace(".", "-") if d else "",
                    "url": f"{base}/{code}/{seq}"})
    return out


def parse_sw(raw, base, code):
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw, re.S):
        a = re.search(r'view\.do\?id=%s&(?:amp;)?seq=(\d+)"[^>]*>(.*?)</a>' % code, tr, re.S)
        d = re.search(r'<td class="date">\s*(20\d\d-\d\d-\d\d)', tr)
        if a:
            out.append({"seq": a.group(1), "title": text(a.group(2)), "date": d.group(1) if d else "",
                        "url": f"{base}/board/view.do?id={code}&seq={a.group(1)}"})
    return out


PARSERS = {"cms": parse_cms, "gnu": parse_gnu, "sw": parse_sw}


def list_url(kind, base, code, page):
    if kind == "cms":
        return f"{base}/article/{code}/list?pageIndex={page}"
    if kind == "gnu":
        return f"{base}/{code}?page={page}"
    return f"{base}/board/list.do?id={code}&page={page}"


def find_boards(host):
    base = f"https://{host}.dongguk.edu"
    # 사이트마다 첫 화면이 /main·/·자바스크립트 이동(/mainPage.do) 중 하나라 다 열어 큰 쪽을 쓴다
    pages = [safe(f"{base}/main"), safe(f"{base}/")]
    for raw in list(pages):
        js = re.search(r'location\.href\s*=\s*["\'](/[^"\']+)', raw)
        if js and len(raw) < 3000:
            pages.append(safe(base + js.group(1)))
    home = max(pages, key=len)
    if len(home) < 3000:
        return []
    boards = set()
    for c in re.findall(r"/article/([A-Za-z0-9_]+)/(?:list|detail)", home):
        if c != "privacyNotice":
            boards.add(("cms", c))
    for c in re.findall(r"/board/(?:list|view)\.do\?id=([A-Za-z0-9]+)", home):
        boards.add(("sw", c))
    # 그누보드: 메뉴 링크(/slug)를 열어 /slug/<번호> 글 링크가 있으면 게시판
    # 학교 CMS 사이트엔 이런 메뉴 링크가 거의 없어 비용이 적다. 사이트당 60개까지만 연다.
    menus = set(re.findall(r'href="(?:https?://%s\.dongguk\.edu)?/([a-z][a-z0-9]*_[a-z0-9_]+)(?:\?[^"]*)?"' % host, home))
    if menus:
        for m in sorted(menus - {"index", "main", "bbs"})[:60]:
            raw = safe(f"{base}/{m}")
            if re.search(r'/%s/\d+' % re.escape(m), raw):
                boards.add(("gnu", m))
    return [(host, base, k, c) for k, c in sorted(boards)]


def score(board):
    host, base, kind, code = board
    rows, newest = [], ""
    for page in (1, 2):
        raw = safe(list_url(kind, base, code, page))
        got = PARSERS[kind](raw, base, code) if raw else []
        if not got:
            break
        rows += got
    since = (datetime.now(KST) - timedelta(days=WINDOW)).strftime("%Y-%m-%d")
    hits, sch, car = [], [], []
    for r in rows:
        newest = max(newest, r["date"])
        if r["date"] < since:
            continue
        if CONTEST_RE.search(r["title"]) and not NOT_ENTRY_RE.search(r["title"]):
            hits.append(r["title"][:60])
        elif SCHOLAR_RE.search(r["title"]):  # 장학 글도 같은 게시판 목록으로 감시한다
            sch.append(r["title"][:60])
        elif CAREER_RE.search(r["title"]):
            car.append(r["title"][:60])
    return {"host": host, "base": base, "kind": kind, "code": code, "rows": len(rows),
            "newest": newest, "hits": len(set(hits)), "scholar_hits": len(set(sch)),
            "career_hits": len(set(car)),
            "examples": sorted(set(hits))[:3] + sorted(set(sch))[:2] + sorted(set(car))[:2]}


def manual_report():
    """공모전 DB의 '직접' 행 = 수집기가 놓친 공고. 링크 도메인별로 세어 다음에 붙일 출처 후보를 보인다."""
    if not os.environ.get("NOTION_TOKEN"):
        return
    try:
        from notion import query_all, CONTEST_DB
        rows = query_all(CONTEST_DB)
    except Exception as e:
        print(f"[직접 추가] 조회 실패: {type(e).__name__} {e}", file=sys.stderr)
        return
    count = {}
    for r in rows:
        p = r["properties"]
        if ((p.get("출처") or {}).get("select") or {}).get("name") != "직접":
            continue
        url = (p.get("링크") or {}).get("url") or ""
        dom = re.sub(r"^www\.", "", url.split("/")[2]) if "//" in url else "(링크 없음)"
        name = "".join(x["plain_text"] for x in p["대회명"]["title"])[:40]
        count.setdefault(dom, []).append(name)
    print(f"[직접 추가] 수집기가 놓쳐 손으로 넣은 공고 {sum(map(len, count.values()))}건")
    for dom, names in sorted(count.items(), key=lambda x: -len(x[1])):
        print(f"  {len(names)}건 {dom}  예: {' | '.join(names[:2])}  ← 수집 출처 후보")


def main():
    hosts = discover_hosts()
    print(f"[탐색] 사이트 {len(hosts)}곳")
    with cf.ThreadPoolExecutor(10) as ex:
        boards = [b for bs in ex.map(find_boards, hosts) for b in bs]
    print(f"[탐색] 게시판 {len(boards)}개")
    with cf.ThreadPoolExecutor(12) as ex:
        scored = list(ex.map(score, boards))
    since = (datetime.now(KST) - timedelta(days=WINDOW)).strftime("%Y-%m-%d")
    keep = sorted((s for s in scored if (s["hits"] or s["scholar_hits"] or s.get("career_hits")) and s["newest"] >= since),
                  key=lambda s: (-s["hits"] - s["scholar_hits"] - s.get("career_hits", 0), s["host"], s["code"]))

    old = []
    if os.path.exists(OUT):
        old = json.load(open(OUT, encoding="utf-8")).get("boards", [])
    key = lambda b: f"{b['host']}/{b['code']}"
    added = sorted({key(b) for b in keep} - {key(b) for b in old})
    dropped = sorted({key(b) for b in old} - {key(b) for b in keep})

    for s in keep:
        print(f"  공모{s['hits']:>2} 장학{s['scholar_hits']:>2} 인턴교육{s.get('career_hits', 0):>2} {s['kind']:3} {s['host']}/{s['code']}  예: {' | '.join(s['examples'][:2])}")
    print(f"[결과] 감시 게시판 {len(keep)}개 · 새로 추가 {len(added)} · 빠짐 {len(dropped)}")
    for a in added:
        print(f"  + {a}")
    for d in dropped:
        print(f"  - {d}")

    manual_report()
    if "--dry-run" in sys.argv:
        return
    if not keep:  # 학교 사이트가 통째로 막힌 날 — 기존 목록을 지우지 않는다
        print("[중단] 찾은 게시판이 0개라 목록을 갱신하지 않음", file=sys.stderr)
        sys.exit(1)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump({"updated": datetime.now(KST).strftime("%Y-%m-%d"), "window_days": WINDOW,
               "boards": [{k: s[k] for k in ("host", "base", "kind", "code", "hits", "scholar_hits", "career_hits", "newest", "examples")}
                          for s in keep]},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"[저장] {OUT}")


if __name__ == "__main__":
    main()
