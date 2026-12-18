"""반도체 교육·공모전 공고 통합 감시 → 노션 자동 등록.

GitHub Actions에서 매일 실행. 클로드 클라우드 루틴은 아웃바운드가 프록시로 전면 차단돼
(구글조차 CONNECT 403) 교육 사이트를 직접 못 읽는다. GitHub 러너는 제약이 없으므로
여기서 원본 사이트를 직접 파싱한다.

소스 → 목적지:
  ISRC (JSON)        → 교육·강의 DB
  IDEC (HTML 테이블)  → 교육·강의 DB
  wevity (HTML 목록)  → 공모전·경진대회 DB   ※ 과학/공학 분야, 상세에서 마감일 확인

중복 판정은 제목이 아니라 '주요 일정'에 심는 [SRC:<소스>:<id>] 마커로 한다.
회차명이 바뀌어도 중복 등록되지 않는다.

환경변수:
  NOTION_TOKEN  노션 내부 통합 시크릿 (DB ID는 notion.py에 상수로 있다)
"""

import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timedelta

from notion import (
    CALENDAR_DB,
    SCHOLAR_DB,
    INTERN_DB,
    INSECURE_HOSTS,
    UA,
    CONTEST_DB,
    EDU_DB,
    KST,
    WEEKDAY_KR,
    api as notion,
    http,
    prop_select,
    prop_text,
    prop_title,
    query_all,
)

import attachments  # 게시글 첨부(hwp·pdf) 텍스트
import scholarships  # 장학 출처(드림스폰·한국장학재단)와 판정
import opportunities  # 인턴·현장실습·기술교육 출처(링커리어·잡알리오)와 판정

DRY = "--dry-run" in sys.argv  # 쓰기 없이 수집 결과만 출력
# 노션 토큰 없이 소스 파서만 검증한다(새 소스를 붙일 때 로컬에서 돌려보는 용도).
COLLECT_ONLY = "--collect-only" in sys.argv
# 특정 소스만 돌린다(--only=기업뉴스룸,성균관대). 깃허브 러너가 미국 IP라 한국 기관
# 일부가 막히는데, 그것만 골라 한국 IP(맥)에서 보충 실행하려고 둔다.
ONLY = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--only=")), "")


def strip_tags(s):
    # 속성값 안의 '<'·'>'가 태그 끝으로 읽히면 속성 조각이 제목에 섞인다
    # (반도체 부트캠프가 title="['em<x>bedded …']"처럼 내보낸다). 속성값을 먼저 비운다.
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s, flags=re.S | re.I)  # 본문에 '$(document).ready…'가 섞이던 것
    s = re.sub(r'="[^"]*"', '=""', s)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).replace("\ufeff", "").replace("\u200b", "").split())


def _curl(url, encoding, timeout=25):
    """urllib이 응답을 못 받는 서버용 대체 경로.

    산업통상부(motir.go.kr)는 깃허브 러너에서 urllib 요청에 끝내 응답하지 않는데
    같은 러너의 curl로는 1초 안에 200이 온다(2026-09-02 실측, 헤더를 맞춰도 동일).
    TLS 협상 차이로 보이고 서버를 고칠 수 없으니 경로를 바꾼다.
    """
    cmd = ["curl", "-sL", "--compressed", "-m", str(timeout), "-A", UA]
    if any(h in url for h in INSECURE_HOSTS):
        cmd.append("-k")  # 중간 인증서를 안 보내는 호스트 (http()와 같은 예외 적용)
    r = subprocess.run(cmd + [url], capture_output=True)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(f"curl 실패 (rc={r.returncode})")
    return r.stdout.decode(encoding, "ignore")


def fetch(url, tries=2, encoding="utf-8"):
    """페이지 HTML을 가져온다. 타임아웃이면 한 번 더 시도하고, 그래도 안 되면 curl로 받는다.

    IDEC이 열흘에 서너 번 urlopen timeout으로 통째로 날아가서(그날 IDEC 수집 0건),
    목록 페이지처럼 실패하면 소스 전체를 잃는 요청에만 쓴다.
    """
    last = None
    for n in range(tries):
        try:
            return http(url, raw=True, encoding=encoding)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                raise  # 차단·404는 재시도해도 같다 (403은 curl로도 뚫리지 않는다)
            last = e
        except Exception as e:
            last = e
        if n < tries - 1:
            print(f"[재시도] {url} — {type(last).__name__} {last}", file=sys.stderr)
            time.sleep(3)
    try:
        out = _curl(url, encoding)
        print(f"[curl 우회] {url}", file=sys.stderr)
        return out
    except Exception:
        raise last


# ---------- 소스별 수집 ----------

def from_isrc(today):
    """서울대 ISRC 교육시스템 일정 JSON. 접수종료일이 오늘 이후인 학생 대상 과정."""
    raw = http(
        "https://isrc.snu.ac.kr/edu/school/info/state/json",
        method="POST",
        data={},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    out = {}
    for row in raw.get("data", []):
        end = (row.get("RECEIVE_END_DT_STR") or "")[:10]
        if not end or end < today:
            continue
        name = (row.get("NAME") or "").strip()
        # (일반) = 재직자 전용 트랙. 같은 교육의 (학생) 트랙이 따로 열리므로 학부생에겐 노이즈.
        if "(일반)" in name:
            continue
        skey = row.get("EVENT_SKEY")
        if skey in out:
            continue
        out[skey] = {
            "target": "edu",
            "marker": f"ISRC:{skey}",
            "title": name,
            "core_title": name,
            "deadline": row.get("RECEIVE_END_DT_STR", ""),
            "status": "신청중" if row.get("STATUS") == "신청" else "예정",
            "link": "https://isrc.snu.ac.kr/edu/school/event/list",
            "note": (
                f"접수 {row.get('RECEIVE_START_DT_STR','')} ~ {row.get('RECEIVE_END_DT_STR','')} · "
                f"교육 {row.get('START_DT_STR','')} ~ {row.get('END_DT_STR','')} · "
                f"주관 서울대 ISRC · 자격요건·비용 확인 필요"
            ),
        }
    return list(out.values())


# IDEC 수강신청은 목록이 둘로 나뉜다. lst2(아카데미)에 공정·패키징 강좌가 몰려 있어
# 둘 다 긁는다. 센터명에 '-아카데미'가 붙어 있어 결과에서 구분된다.
IDEC_LISTS = (
    ("https://www.idec.or.kr/edu/apply/list/", "석·박사 우선"),
    ("https://www.idec.or.kr/edu/apply/lst2/", "재직자 우선(아카데미)"),
)

# 학기 기간(개강~종강). 평일 대면·실시간 교육이 이 안에 시작하면 수업과 겹쳐 못 간다.
# 방학(12월 말~2월, 6월 말~8월) 교육은 경고하지 않는다.
# 2026-2 종강은 16주차(12/16~) 기말 뒤라 12/22로 잡았다(학사 공지 기준 추정).
SEMESTERS = (
    ("2026-09-01", "2026-12-22"),
    ("2027-03-02", "2027-06-22"),
    ("2027-09-01", "2027-12-22"),
)
# 학적상 학년. 2026-2까지 3학년, 2027학년도(3/1)부터 4학년(전공 48/60 → 4학년에 12학점).
GRADE4_FROM = "2027-03-01"


def my_grade(on):
    """그 날짜 기준 학년. 날짜를 모르면 오늘 기준."""
    return 4 if (on or datetime.now(KST).strftime("%Y-%m-%d")) >= GRADE4_FROM else 3


def in_semester(d):
    return bool(d) and any(a <= d[:10] <= b for a, b in SEMESTERS)


def attend_warnings(target, edu_s):
    """실제로 못 듣는 강좌를 노트 앞에 표시한다. 판단 근거는 남기고 등록은 유지한다.

    IDEC 수강대상은 '권장'이라 표기와 실제 신청 가능 여부가 자주 어긋난다
    (3학년이 '학부 4학년 이상' 강좌를 신청하는 건 되고,
     '학부생(졸업생 이상만)'처럼 학부를 적어놓고 재학생을 빼기도 한다).
    그래서 자동으로 빼지 않고 경고만 붙인다.
    """
    warn = []
    if target:
        if "학부" not in target:
            warn.append("⚠️학부생 대상 아님")
        elif "졸업생" in target:
            warn.append("⚠️학부 재학생 제외(졸업생 이상)")
        else:
            # '학부 4학년 이상' 같은 표기. 권장일 뿐이라 빼지는 않고 표시만 한다.
            g = re.search(r"학부\s*(\d)\s*(?:학년|년차)", target)
            grade = my_grade(edu_s)
            if g and int(g.group(1)) > grade:
                warn.append(f"⚠️학부 {g.group(1)}학년 이상(교육 시점 {grade}학년)")
    if in_semester(edu_s):
        warn.append("⚠️학기 중 — 수업과 겹침")
    return warn


def from_idec(today):
    """IDEC 단기교육 수강신청 목록(HTML 테이블) 두 종류.

    컬럼: 센터명 | 강의형태 | 강의제목 | 강의일자+신청기간 | 상태
    신청기간이 강의일자 뒤에 붙어 한 셀에 들어 있어 날짜 2쌍을 순서로 구분한다.

    목록의 신청기간은 '우선신청 + 전체신청'을 합친 구간이라 학부·비재직자가 실제로
    신청을 넣을 수 있는 날과 다르다(예: 목록 08-04~08-13 = 재직자 08-04~08-10 +
    전체 08-11~08-13). 진짜 시작일은 상세의 '전 체' 구간에서 뽑는다.
    끝나는 날은 둘이 같아서 마커·마감은 목록 값을 그대로 쓴다(기존 등록분과 호환).
    """
    out = []
    for list_url, kind in IDEC_LISTS:
        raw = fetch(list_url)
        # tr 여는 태그까지 통째로 잡는다 — 강좌번호(no=)가 <tr onclick=...>에 들어 있다.
        for tr in re.findall(r"<tr[^>]*>.*?</tr>", raw, re.S):
            cells = [strip_tags(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
            if len(cells) < 5 or cells[0] == "센터명":
                continue
            center, _fmt, title, dates, status = cells[0], cells[1], cells[2], cells[3], cells[4]
            found = re.findall(r"(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})", dates)
            if len(found) < 2:
                continue
            (edu_s, edu_e), (app_s, app_e) = found[0], found[1]
            if app_e < today:  # 신청 마감 지난 강좌는 스킵
                continue
            # 상세 페이지에서 수강대상과 '전 체' 신청구간을 뽑는다.
            # (IDEC 강좌는 대부분 "학부3학년 이상"이지만 "석박사 우선" 표기가 헷갈려서 명시한다)
            target, whole, priority_only = "", None, False
            no = re.search(r"no=(\d+)", tr)
            if no:
                try:
                    det = strip_tags(http(f"https://www.idec.or.kr/edu/apply/view/?&no={no.group(1)}", raw=True))
                    m = re.search(r"수강대상\s*(.+?)\s*(?:사전지식|선수과목|강의목)", det)
                    if m:
                        # 40자로 자르면 뒤에 붙는 단서를 놓친다. 광운대 '첨단 반도체 재료 및
                        # 소자 설계'가 딱 잘린 자리 뒤에서 '학부생(졸업생 이상만)'이라고 못 박는다.
                        target = m.group(1).strip()[:120]
                    w = re.search(r"전\s*체\s*:\s*(\d{4}-\d{2}-\d{2})[^~]*~\s*(\d{4}-\d{2}-\d{2})", det)
                    if w:
                        whole = w.group(1, 2)
                    elif "신청 및 취소기간" in det:
                        # 우선대상 전용 강좌(전체 구간 없음) — 학부생은 신청 자체가 안 된다.
                        priority_only = True
                except Exception:
                    pass  # 상세를 못 읽으면 목록 정보만으로 등록한다
            # 전체 구간이 없거나 시작>끝으로 뒤집혀 있으면(고려대 아카데미가 이렇게 낸다)
            # 비재직자·학부생은 신청 창이 아예 안 열린다 — 등록해봐야 못 넣는다.
            if priority_only or (whole and whole[0] > whole[1]):
                continue
            if whole and whole[1] < today:
                continue
            warn = attend_warnings(target, edu_s)
            out.append({
                "target": "edu",
                # IDEC은 안정적인 강좌 ID가 노출되지 않아 센터+제목+신청마감으로 식별자를 만든다.
                "marker": f"IDEC:{center}-{title}-{app_e}"[:90],
                "title": f"{title} ({center})",
                "core_title": title,
                "deadline": app_e,
                "status": "신청중" if "신청중" in status else "예정",
                "link": list_url,
                "note": (
                    f"{' '.join(warn) + ' · ' if warn else ''}"
                    f"신청 {app_s} ~ {app_e} · 교육 {edu_s} ~ {edu_e} · {center}"
                    f"{f' · 학부·비재직자 신청 {whole[0]} ~ {whole[1]}' if whole else ''}"
                    f"{f' · 대상: {target}' if target else ''}"
                    f" · IDEC 상태:{status} · ⚠️수강신청 정오 오픈·선착순({kind})"
                ),
            })
    return out


# 위비티 분야코드 22 = 과학/공학. 예전엔 20(웹/모바일)을 반도체 키워드로 걸렀는데
# 목록 제목에 '반도체'가 들어가는 공모전이 거의 없어 매일 0건이었다(2026-08-09 수정).
# 하드웨어·임베디드·경진대회는 전부 22에 모이므로 카테고리 자체를 신뢰하고,
# 나이·신분 때문에 애초에 못 나가는 것만 걸러낸다.
WEVITY_LIST = "https://www.wevity.com/?c=find&s=1&gub=1&cidx=22"
# 과학/공학(22)은 전부, 웹/모바일/IT(20)·게임/소프트웨어(21)는 개발·해커톤 성격만 받는다
# (이 두 분야는 AI 영상·숏폼 공모전이 절반이라 그대로 받으면 잡음이 된다).
WEVITY_EXTRA_CATS = (20, 21)
TECH_CONTEST_RE = re.compile(
    r"해커톤|hackathon|챌린지|challenge|경진대회|올림피아드|대회|ICPC|알고리즘|코딩|프로그래밍|개발|"
    r"임베디드|반도체|NPU|칩|회로|로봇|IoT|하드웨어|자율주행|데이터|인공지능|AI|에이전트|LLM|SW", re.I)
NON_DEV_RE = re.compile(r"영상|UCC|뮤직|숏폼|쇼츠|웹툰|사진|광고|마케팅|캐릭터|슬로건|네이밍|시나리오|영화|콘텐츠 제작|수기|에세이|홍보")
WEVITY_PAGES = 2          # 목록 1페이지 15건. 2페이지면 접수중인 건 대부분 덮는다
WEVITY_MAX_DETAIL = 40    # 상세 조회 상한 (1건당 1요청, 분야 3개 합계)

# 제목만 봐도 대상이 아닌 것 — 상세를 볼 필요도 없다
WEVITY_SKIP_TITLE = ("청소년", "중학생", "고교생", "고등학생", "초등", "어린이", "유아", "학부모", "교원", "교사")
# 상세 '응모대상'은 고정 분류(대학생/일반인/청소년/어린이/제한없음/기타)다.
# '기타'는 기업 공모전이 흔히 쓰는 값이라 살려야 한다 — 초·중·고 전용만 걸러낸다.
WEVITY_TARGET_KIDS = ("청소년", "어린이", "초등")


def wevity_detail(ix):
    """상세페이지의 정보 테이블을 dict로. 목록엔 D-day뿐이라 실제 마감일은 여기 있다."""
    raw = fetch(f"{WEVITY_LIST}&gbn=view&ix={ix}")
    m = re.search(r'<ul class="cd-info-list">(.*?)</ul>', raw, re.S)
    if not m:
        return {}
    info = {}
    for li in re.findall(r"<li[^>]*>(.*?)</li>", m.group(1), re.S):
        t = strip_tags(li)
        for key in ("접수기간", "응모대상", "주최/주관", "1등 상금", "총 상금", "홈페이지"):
            if t.startswith(key):
                info[key] = t[len(key):].strip()
                break
    return info


def from_wevity(today):
    """위비티 과학/공학 공모전 — 접수중인 것만, 상세에서 마감일·응모대상 확인."""
    out, seen, detail_calls = [], set(), 0
    pages = [(None, gp) for gp in range(1, WEVITY_PAGES + 1)]
    pages += [(c, 1) for c in WEVITY_EXTRA_CATS]
    for cat, gp in pages:
        base = WEVITY_LIST if cat is None else WEVITY_LIST.replace("cidx=22", f"cidx={cat}")
        raw = fetch(f"{base}&gp={gp}")
        ul = re.search(r'<ul class="list">(.*?)</ul>', raw, re.S)
        if not ul:
            continue
        for li in re.findall(r"<li[^>]*>(.*?)</li>", ul.group(1), re.S):
            ix = re.search(r"ix=(\d+)", li)
            if not ix or ix.group(1) in seen:
                continue
            text = strip_tags(li)
            # D-N만 남긴다. D+N은 이미 마감된 공고.
            if not re.search(r"\bD-\d+", text):
                continue
            # "제목 [SPECIAL] 분야 : a, b 주최사 D-25 접수중 9,789"
            title = re.split(r"\s*분야\s*:", text)[0]
            title = re.sub(r"\s*(SPECIAL|IDEA)\s*$", "", title).strip()
            if not title or any(k in title for k in WEVITY_SKIP_TITLE):
                continue
            if cat is not None and (not TECH_CONTEST_RE.search(title) or NON_DEV_RE.search(title)):
                continue  # IT·SW 분야의 비개발 공모전
            if detail_calls >= WEVITY_MAX_DETAIL:
                continue
            seen.add(ix.group(1))
            detail_calls += 1
            info = wevity_detail(ix.group(1))
            time.sleep(0.3)

            target = info.get("응모대상", "")
            tokens = [t.strip() for t in target.split(",") if t.strip()]
            if tokens and all(any(k in t for k in WEVITY_TARGET_KIDS) for t in tokens):
                continue  # 초·중·고 전용

            period = info.get("접수기간", "")
            dates = re.findall(r"\d{4}-\d{2}-\d{2}", period)
            deadline = dates[-1] if dates else ""
            status = "예정" if "접수예정" in text else "접수중"

            verdict, why = contest_eligibility(title, f"응모대상: {target}" if target else "")
            note = " · ".join(x for x in (
                "위비티",
                f"참가 {verdict}: {why}",
                f"주최 {info['주최/주관']}" if info.get("주최/주관") else "",
                f"대상 {target}" if target else "",
                f"접수 {period}" if period else "",
                f"1등 {info['1등 상금']}" if info.get("1등 상금") else "",
                f"공식 {info['홈페이지']}" if info.get("홈페이지") else "",
                "" if deadline else "⚠️접수마감일 직접 확인 필요",
            ) if x)

            out.append({
                "target": "contest",
                "marker": f"WEVITY:{ix.group(1)}",
                "title": title[:120],
                "core_title": title[:120],
                "deadline": deadline,
                "status": status,
                "link": f"{WEVITY_LIST}&gbn=view&ix={ix.group(1)}",
                "origin": "외부",
                "eligibility": verdict,
                "note": note,
            })
    return out


# ---------- 링커리어 공모전 (해커톤·개발 대회) ----------
# 목록 페이지의 __NEXT_DATA__ 안 Apollo 캐시에 Activity가 그대로 들어 있다(로그인 불필요).
# 카테고리 33=게임/소프트웨어, 35=과학/공학·IT(AI 대회가 몰림). 위비티와 같은 키워드 필터를 건다.
LINKAREER_LIST = ("https://linkareer.com/list/contest?filterType=CATEGORY&filterBy_categoryIDs={cat}"
                  "&orderBy_direction=DESC&orderBy_field=CREATED_AT&page={page}")
LINKAREER_CATS = (33, 35)
LINKAREER_PAGES = 2


def linkareer_body(aid):
    """상세 페이지 본문 텍스트(참가대상 판정용). 실패하면 빈 문자열 — 판정은 '확인필요'로 남는다."""
    try:
        raw = fetch(f"https://linkareer.com/activity/{aid}")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', raw, re.S)
        st = json.loads(m.group(1))["props"]["pageProps"].get("__APOLLO_STATE__", {})
        a = st.get(f"Activity:{aid}", {})
        det = a.get("detailText") or ""
        if isinstance(det, dict):  # {'__ref': 'DetailText:..'} 형태
            det = st.get(det.get("__ref", ""), {}).get("text", "")
        return strip_tags(str(det))[:4000]
    except Exception:
        return ""


def from_linkareer(today):
    out, seen = [], set()
    for cat in LINKAREER_CATS:
        for page in range(1, LINKAREER_PAGES + 1):
            raw = fetch(LINKAREER_LIST.format(cat=cat, page=page))
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', raw, re.S)
            if not m:
                raise ValueError("링커리어 __NEXT_DATA__ 없음 (페이지 구조 변경)")
            state = json.loads(m.group(1))["props"]["pageProps"].get("__APOLLO_STATE__", {})
            for key, a in state.items():
                if not key.startswith("Activity:") or a.get("id") in seen:
                    continue
                seen.add(a["id"])
                title = (a.get("title") or "").strip()
                if not title or any(k in title for k in WEVITY_SKIP_TITLE):
                    continue
                if not TECH_CONTEST_RE.search(title) or NON_DEV_RE.search(title):
                    continue
                close = a.get("recruitCloseAt")
                deadline = ""
                if close:
                    deadline = datetime.fromtimestamp(close / 1000, KST).strftime("%Y-%m-%d")
                    if deadline < today:
                        continue
                org = a.get("organizationName") or ""
                body = linkareer_body(a["id"])
                time.sleep(0.3)
                verdict, why = contest_eligibility(title, body or title)
                out.append({
                    "target": "contest",
                    "marker": f"LINKAREER:{a['id']}",
                    "title": title[:120],
                    "core_title": title[:120],
                    "deadline": deadline,
                    "status": "접수중",
                    "link": f"https://linkareer.com/activity/{a['id']}",
                    "origin": "외부",
                    "eligibility": verdict,
                    "note": " · ".join(x for x in (
                        "링커리어",
                        f"주최 {org}" if org else "",
                        f"마감 {deadline}" if deadline else "⚠️마감일 직접 확인 필요",
                        f"참가 {verdict}: {why}",
                    ) if x),
                })
    return out


KSIA_LIST = (
    "https://infra.ksia.or.kr/user/Wo/WoUser0101.do"
    "?SCH_PRM_GB=002&TAB_ID=1&CURRENT_MENU_CODE=MENU0039&TOP_MENU_CODE=MENU0039"
)
KSIA_DETAIL = (
    "https://infra.ksia.or.kr/user/Wo/WoUser0101V.do"
    "?SCH_PRM_GB=002&TAB_ID=2&CURRENT_MENU_CODE=MENU0039&TOP_MENU_CODE=MENU0039&WO_SEQ="
)


def from_ksia(today):
    """KSIA 인프라 '비재직자'(SCH_PRM_GB=002) 목록 — 학생 대상 공정교육.

    재직자 탭(001)은 학생이 못 듣지만, 비재직자 탭엔 한양대·삼성전자교수진 등
    학부생 공정교육이 올라온다. 이걸 안 봐서 한양대 특별과정을 놓쳤다(2026-07-15).

    목록: fnMoveView('SEQ','TAB') 링크 + 제목. 제목에 '(마감)'이 붙으면 종료.
    상세: WoUser0101V.do?...&WO_SEQ=SEQ 에서 날짜쌍 2개(모집/교육) + 대상 파싱.
    """
    raw = http(KSIA_LIST, raw=True)
    rows = re.findall(r"fnMoveView\('(\d+)','\d+'\);\"[^>]*>([^<]+)</a>", raw)
    out = []
    for seq, title in rows:
        title = html.unescape(title).strip()
        if "마감" in title:
            continue
        # 상세에서 날짜 확정
        try:
            detail = strip_tags(http(KSIA_DETAIL + seq, raw=True))
        except Exception:
            continue
        dates = re.findall(r"(\d{4})\.(\d{2})\.(\d{2})\s*~\s*(\d{4})\.(\d{2})\.(\d{2})", detail)
        if not dates:
            continue
        (_, _, _, ry, rm, rd) = dates[0]  # 첫 쌍 = 모집기간, 뒤 3개가 종료일
        apply_end = f"{ry}-{rm}-{rd}"
        if apply_end < today:  # 모집 마감 지남
            continue
        edu = ""
        if len(dates) >= 2:
            d = dates[1]
            edu = f"{d[0]}-{d[1]}-{d[2]} ~ {d[3]}-{d[4]}-{d[5]}"
        # 대상/자격 한 줄 (있으면)
        tgt = re.search(r"(대상|자격)[^가-힣]{0,3}([가-힣0-9()\s·,]{5,60})", detail)
        target_note = f" · 대상: {tgt.group(2).strip()}" if tgt else ""
        # 제목 뒤 괄호 안내문구(모집오픈 등)는 떼어낸다
        clean = re.sub(r"\s*\([^)]*모집[^)]*\)\s*$", "", title)
        out.append({
            "target": "edu",
            "marker": f"KSIA:{seq}",
            "title": f"{clean} (KSIA)",
            "core_title": clean,
            "deadline": apply_end,
            "status": "신청중",
            "link": KSIA_DETAIL + seq,
            "note": f"모집 ~{apply_end}{f' · 교육 {edu}' if edu else ''}{target_note} · KSIA 인프라 비재직자 · ⚠️자격요건 직접 확인",
        })
    return out


# 대학 학과 게시판 — 개별 대학 자체 모집(건국대 공정실습 등)은 ISRC·IDEC에 안 뜬다.
# 한국 대학 게시판은 대부분 같은 CMS(URL이 .../artclList.do)라 파서 하나로 여러 곳을 본다.
# (게시판명, 목록 URL, 도메인) — 관심 학과를 여기에 추가하면 된다.
UNIV_BOARDS = [
    # 반도체 실습 모집은 학과가 아니라 본부 취업/일자리 게시판에 뜬다(2026-07-14 실제 확인).
    ("건국대 취업", "https://www.konkuk.ac.kr/bbs/job/4083/artclList.do", "https://www.konkuk.ac.kr"),
]
# 제목에 이 중 하나라도 있어야 반도체 교육 공고로 본다. '실습'만으론 현장실습 등이 걸려 오탐이 난다.
UNIV_KEYWORDS = ("반도체", "공정실습", "공정 실습", "공정교육", "반도체공정", "소자공정")


def from_univ(today):
    """관심 학과 게시판에서 반도체 공정교육 모집 글만 골라낸다.

    게시판 목록엔 마감일이 없다(상세 글 본문에만 있고 형식이 제각각). 그래서
    '발견'까지만 하고 마감일·자격은 게시글 직접 확인으로 넘긴다 — 건국대를 놓친 건
    발견 자체를 못 한 것이라, 발견만 돼도 절반은 해결된다.
    """
    out = []
    for name, list_url, base in UNIV_BOARDS:
        try:
            raw = http(list_url, raw=True)
        except Exception as e:
            print(f"[대학게시판] {name} 접속 실패: {type(e).__name__} {e}", file=sys.stderr)
            continue
        for tr in re.findall(r"<tr[^>]*>.*?</tr>", raw, re.S):
            a = re.search(r'<a[^>]*href="([^"]*artclView\.do)"[^>]*>(.*?)</a>', tr, re.S)
            if not a:
                continue
            title = strip_tags(a.group(2))
            title = re.sub(r"\s*(새글|NEW)\s*$", "", title)  # 게시판 NEW 배지 제거
            if not any(k in title for k in UNIV_KEYWORDS):
                continue
            m = re.search(r"/(\d+)/artclView", a.group(1))  # 글번호 = 고유 ID
            seq = m.group(1) if m else title[:24]
            date = re.search(r"20\d\d[-.]\d\d[-.]\d\d", tr)
            # 게시일이 오래된 글은 지난 회차다 — 최근 120일 내 게시된 것만 남긴다.
            if date:
                try:
                    d = datetime.strptime(re.sub(r"[.]", "-", date.group(0)), "%Y-%m-%d").date()
                    if (datetime.now(KST).date() - d).days > 120:
                        continue
                except ValueError:
                    pass
            out.append({
                "target": "edu",
                "marker": f"UNIV:{seq}",
                "title": f"{title[:70]} ({name})",
                "core_title": title,
                "deadline": "",  # 게시판 목록엔 마감일 없음 → 게시글 직접 확인
                "status": "신청중",
                "link": base + a.group(1),
                "note": f"{name} 게시판 · 게시 {date.group(0) if date else '?'} · ⚠️마감일·자격·비용은 게시글 직접 확인 필요",
            })
    return out


# 한국나노기술원(KANC) 교육 게시판 — 반도체 단위공정(포토·식각·박막·CMP)·장비 실습 교육.
# 나노팹 보유 기관이라 IDEC(설계 위주)·ISRC가 안 잡는 '공정' 실습이 여기 뜬다.
# 게시판(css.kanc.re.kr)이라 목록엔 마감일이 없어 발견까지만 하고 마감·자격은 게시글로 넘긴다.
KANC_LIST = "https://css.kanc.re.kr/cgnb02/snb05.do"
KANC_BASE = "https://css.kanc.re.kr"
# 이 게시판은 교육 전용이지만 학점은행제 안내 등 행정글도 섞여, 교육성 키워드가 있어야 등록한다.
KANC_KEYWORDS = ("교육", "실습", "육성", "양성", "모집", "공정", "장비")


def from_kanc(today):
    """KANC 교육 게시판에서 반도체 공정·장비 교육 모집 글을 골라낸다."""
    out = []
    try:
        raw = http(KANC_LIST, raw=True)
    except Exception as e:
        print(f"[KANC] 접속 실패: {type(e).__name__} {e}", file=sys.stderr)
        return out
    for tr in re.findall(r"<tr[^>]*>.*?</tr>", raw, re.S):
        a = re.search(r'<a[^>]*href="([^"]*mode=view[^"]*)"[^>]*>(.*?)</a>', tr, re.S)
        if not a:
            continue
        title = strip_tags(a.group(2))
        if "마감" in title:  # [마감] 접두가 붙은 글은 종료
            continue
        # 개방장비·장비사용 교육은 "해당 장비 직접 사용 계획"이 있는 실사용자 전용이라
        # (순수 교육·취업 목적 수강 불가) 학부 취업준비생에겐 부적합 → 제외.
        if any(x in title for x in ("[장비]", "개방장비", "오픈팹", "장비 사용", "장비사용")):
            continue
        if not any(k in title for k in KANC_KEYWORDS):
            continue
        cid = re.search(r"cid=(\d+)", tr)
        seq = cid.group(1) if cid else title[:24]
        date = re.search(r"20\d\d[-.]\d\d[-.]\d\d", tr)
        if date:  # 오래된 회차(120일 초과)는 지난 것으로 본다
            try:
                d = datetime.strptime(re.sub(r"[.]", "-", date.group(0)), "%Y-%m-%d").date()
                if (datetime.now(KST).date() - d).days > 120:
                    continue
            except ValueError:
                pass
        href = html.unescape(a.group(1))
        out.append({
            "target": "edu",
            "marker": f"KANC:{seq}",
            "title": f"{title[:70]} (KANC)",
            "core_title": title,
            "deadline": "",  # 게시판 목록엔 마감일 없음 → 게시글 직접 확인
            "status": "신청중",
            "link": KANC_BASE + href,
            "note": f"한국나노기술원 교육 · 게시 {date.group(0) if date else '?'} · ⚠️마감일·자격·비용은 게시글 직접 확인 필요",
        })
    return out


# 나노종합기술원(NNFC) 교육일정 — 반도체 첨단패키징 등 공정 전문교육.
# 교육 목록 페이지는 JS 렌더라 안 되지만, 그 페이지가 부르는 JSON API(list_json.do)를 직접 친다.
# 캘린더 이벤트 형식(title + start/end epoch ms)이라 접수 마감일은 없어 게시글 확인으로 넘긴다.
NNFC_JSON = "https://www.nnfc.re.kr/prog/edu/kor/sub01_03_04/list_json.do"
NNFC_VIEW = "https://www.nnfc.re.kr/prog/edu/kor/sub01_03_04/list.do"
NNFC_KEYWORDS = ("반도체", "공정", "패키징", "소자", "리소", "증착", "식각", "박막")


def from_nnfc(today):
    """NNFC 교육일정 JSON에서 반도체 공정 교육만. 교육 종료일이 지난 회차는 제외."""
    raw = http(NNFC_JSON, headers={"X-Requested-With": "XMLHttpRequest"})
    out = []
    for ev in raw if isinstance(raw, list) else []:
        title = (ev.get("title") or "").strip()
        if not any(k in title for k in NNFC_KEYWORDS):
            continue
        if "마감" in title or "완료" in title or "종료" in title:  # (모집완료) 등 접수 끝난 회차
            continue
        s, e = ev.get("start"), ev.get("end")
        edu = ""
        if s:
            sd = datetime.fromtimestamp(s / 1000, KST).strftime("%Y-%m-%d")
            ed = datetime.fromtimestamp(e / 1000, KST).strftime("%Y-%m-%d") if e else sd
            if ed < today:  # 교육이 이미 끝난 회차
                continue
            edu = f"{sd} ~ {ed}"
        out.append({
            "target": "edu",
            "marker": f"NNFC:{ev.get('_id')}",
            "title": f"{title[:70]} (NNFC)",
            "core_title": title,
            "deadline": "",  # JSON엔 교육일만 있고 접수 마감이 없음 → 게시글 확인
            "status": "예정" if edu and edu[:10] > today else "신청중",
            "link": NNFC_VIEW,
            "note": f"나노종합기술원(NNFC){f' · 교육 {edu}' if edu else ''} · ⚠️접수기간·자격·비용은 홈페이지 직접 확인 필요",
        })
    return out



# ---------- 교내 게시판 (동국대) ----------
# ISRC·IDEC 같은 외부 기관은 '반도체 교육'만 다루지만, 본인이 실제로 신청할 수 있는
# 교내 프로그램·장학은 학교 게시판에만 뜬다. 2026-09-09 실측으로 살아 있는 게시판만 넣었다.
# (전자전기 job·JnP 게시판은 각각 2023-09, 2024-12에서 멈춰 있어 감시 가치가 없다.)
#
# 동국대 CMS는 레이아웃이 둘이다:
#   본부(www)  ul.board_list > li  + <p class="tit">
#   단대·학과   table > tr          + td.td_tit
# 링크도 두 형식(goDetail(seq) / href=".../detail/seq")이라 둘 다 읽는다.
DGU_BOARDS = (
    # (표시명, 베이스, 게시판코드, 목적지, 볼 페이지 수)
    ("첨단융합대", "https://ai.dongguk.edu", "notice", "edu", 1),      # 시스템반도체학부 소속 단대
    ("첨단융합대 대외활동", "https://ai.dongguk.edu", "notice2", "edu", 1),
    ("전자전기공학부", "https://dee.dongguk.edu", "notice1", "edu", 1),
)
# 장학공지는 2026-12-18부터 from_dgu_contests가 다른 교내 게시판과 함께 읽는다(장학 글 분기).

# 반도체 게시판이 아닌 곳(단대 공지·장학공지)에서 건질 글을 고르는 키워드.
# '실습'·'특강'만으론 교양 특강까지 걸려 오탐이 난다.
DGU_SEMI_KW = (
    "반도체", "소자", "공정", "웨이퍼", "패키징", "soc", "회로", "칩", "팹", "나노",
    "semiconductor", "mems", "센서", "임베디드", "fpga", "verilog", "양자",
)
DGU_MONEY_KW = ("장학", "학자금", "등록금", "지원금", "생활비")

# 지역 연고가 있어야 신청할 수 있는 장학. 이런 글은 버리지 않고 '연고필요'로 표시만 한다
# (사용자가 해당 지역 연고일 수 있으므로 판단을 사람에게 넘긴다).
DGU_REGION_KW = (
    "통영", "익산", "포항", "성남", "인천", "대전", "울산", "달서", "광산", "은평",
    "지역인재", "출신", "거주", "주민등록", "시장학", "군장학", "구장학",
)
# 학부생이 아예 지원할 수 없는 것들 — 제목·본문에 이게 있으면 '대상아님'.
DGU_EXCLUDE_KW = ("대학원생 대상", "석·박사", "석박사과정", "박사과정", "고졸 후학습자", "재직자")

# 본인 학자금 지원구간. 공고가 'N구간(분위) 이하'를 요구하면 이 값과 비교해 대상 여부를 가른다.
MY_INCOME_TIER = 7


def dgu_parse(raw, base, board):
    """동국대 CMS 목록 파싱 — 두 레이아웃을 모두 읽는다."""
    out = []
    if "td_tit" in raw:  # 단대·학과 레이아웃
        for tr in re.findall(r"<tr>(.*?)</tr>", raw, re.S):
            tit = re.search(r'<td class="td_tit">(.*?)</td>', tr, re.S)
            seq = re.search(r"goDetail\((\d+)\)", tr) or re.search(r"/detail/(\d+)", tr)
            if not (tit and seq):
                continue
            title = strip_tags(re.sub(r"<img[^>]*>", "", tit.group(1)))
            date = re.search(r"(20\d\d-\d\d-\d\d)", tr)
            out.append((seq.group(1), title, date.group(1) if date else ""))
    else:  # 본부 레이아웃 — li가 중첩돼 있어 goDetail 위치로 항목을 나눈다
        hits = list(re.finditer(r"goDetail\((\d+)\)", raw))
        for i, m in enumerate(hits):
            end = hits[i + 1].start() if i + 1 < len(hits) else min(len(raw), m.end() + 2000)
            blk = raw[m.end():end]
            # 본부는 <p class="tit">, 컴퓨터·AI학부는 <a onclick="goDetail(n)"> 안에 제목이 바로 있다
            tit = re.search(r'<p class="tit">(.*?)</p>', blk, re.S) or re.search(r"^[^>]*>(.*?)</a>", blk, re.S)
            if not tit:
                continue
            title = re.sub(r"^(공지|NEW|새글)\s*", "", strip_tags(tit.group(1)))
            date = re.search(r"(20\d\d[.-]\d\d[.-]\d\d)", blk)
            out.append((m.group(1), title, re.sub(r"[.]", "-", date.group(1)).rstrip("-") if date else ""))
    seen, res = set(), []
    for seq, title, date in out:
        if seq in seen or not title:
            continue
        seen.add(seq)
        res.append({"seq": seq, "title": title, "date": date,
                    "url": f"{base}/article/{board}/detail/{seq}"})
    return res


# 제목에 박힌 마감 표기: '(~9/18)', '(9/1(화)~9/18(금))', '~ 2026.9.11.', '(~09/30)'
DEADLINE_PATS = (
    re.compile(r"~\s*(20\d\d)[.\-/]\s*(\d{1,2})[.\-/]\s*(\d{1,2})"),
    re.compile(r"~\s*(\d{1,2})\s*[./]\s*(\d{1,2})"),
)


def dgu_deadline(title, posted):
    """제목에서 신청마감을 뽑는다. 연도가 없으면 게시일 기준으로 채운다.

    게시일이 12월인데 마감이 1월이면 다음 해다 — 연말 공고에서 실제로 나오는 경우라
    월 역전이면 +1년 한다. 못 뽑으면 빈 문자열(= 게시글 직접 확인)."""
    title = re.sub(r"~\s*(\d\d)\s*\.\s*(\d{1,2})\s*\.\s*(\d{1,2})", r"~20\1.\2.\3", title)  # '~27.01.10'
    m = DEADLINE_PATS[0].search(title)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        try:
            return f"{y:04d}-{mo:02d}-{d:02d}" if datetime(y, mo, d) else ""
        except ValueError:
            return ""
    m = DEADLINE_PATS[1].search(title)
    if not m or not posted:
        return ""
    mo, d = int(m.group(1)), int(m.group(2))
    try:
        py, pm = int(posted[:4]), int(posted[5:7])
        year = py + 1 if mo < pm - 6 else py
        datetime(year, mo, d)  # 2/31 같은 값 방어
        return f"{year:04d}-{mo:02d}-{d:02d}"
    except ValueError:
        return ""


# '3구간 이하'가 자격 요건인지 우선선발 기준인지가 갈린다. 고양이엄마(송수경)장학은
# 자격이 '재학생 + 평점 3.5'이고 3구간은 우선선발일 뿐이라, 구간만 보고 잘라내면
# 400만원짜리를 놓친다. 뒤에 우선/우대 문구가 붙으면 자격 조건으로 읽지 않는다.
TIER_RE = re.compile(r"(\d)\s*(?:구간|분위)\s*이하")
TIER_PRIORITY_RE = re.compile(r"(\d)\s*(?:구간|분위)\s*이하[^.]{0,20}(우선|우대)")


def scholar_eligibility(title, body):
    """소득 7구간 기준으로 지원 가능 여부를 가른다.

    공고가 요구하는 구간이 본인 구간보다 낮으면 '대상아님'. 지역 연고를 요구하면
    '연고필요'(본인이 그 지역 연고일 수 있으니 버리지 않는다). 판단 근거가 없으면
    '조건확인' — 추측으로 '지원가능'을 붙이지 않는다."""
    t = f"{title} {body}"
    if any(k in t for k in DGU_EXCLUDE_KW):
        return "대상아님", "학부생 대상 아님"
    pri = TIER_PRIORITY_RE.search(t)
    if pri:
        return "조건확인", f"{pri.group(1)}구간 이하 우선선발 — 본인 {MY_INCOME_TIER}구간이라 후순위지만 지원 가능"
    m = TIER_RE.search(t)
    if m:
        need = int(m.group(1))
        if need < MY_INCOME_TIER:
            return "대상아님", f"{need}구간 이하 요구 (본인 {MY_INCOME_TIER}구간)"
        return "지원가능", f"{need}구간 이하 — 본인 {MY_INCOME_TIER}구간 해당"
    if any(k in t for k in DGU_REGION_KW):
        return "연고필요", "지역 연고·출신 요건 있음"
    return "조건확인", ""


def scholar_kind(title, body):
    """앞 규칙이 이긴다. nDRIMS 신청은 학교가 굴리는 장학이라, 본문에 '한국장학재단'이
    스쳐 지나가도(이중수혜 안내 등) 국가장학으로 분류하지 않는다."""
    t = f"{title} {body}"
    if "학자금대출" in t or "대출이자" in t:
        return "대출"
    if any(k in t for k in DGU_REGION_KW):
        return "지역연고"
    if "ndrims" in t.lower() or "엔드림스" in t:
        return "교내"
    if "국가장학금" in title or "주거안정장학" in title:
        return "국가"
    if "재단" in title or "[홍보]" in title:
        return "교외재단"
    return "교내"


AMOUNT_RE = re.compile(r"(\d[\d,]*\s*만\s*원|\d[\d,]{5,}\s*원|전액)")


def from_dgu(today):
    """교내 게시판에서 반도체 프로그램과 장학 공고를 긁는다.

    장학은 상세 본문까지 읽어 자격·금액을 뽑는다(목록 제목만으론 구간 조건을 알 수 없다).
    반도체 쪽은 목록만 읽고 상세는 사람에게 넘긴다 — 게시판 글 형식이 제각각이라
    본문 파싱이 오히려 틀린 정보를 만든다."""
    out = []
    for name, base, board, target, pages in DGU_BOARDS:
        rows, seen = [], set()
        for page in range(1, pages + 1):
            try:
                raw = http(f"{base}/article/{board}/list?pageIndex={page}", raw=True)
            except Exception as e:
                print(f"[교내게시판] {name} {page}페이지 접속 실패: {type(e).__name__} {e}", file=sys.stderr)
                continue
            for row in dgu_parse(raw, base, board):
                if row["seq"] in seen:  # 상단 고정 공지는 모든 페이지에 반복된다
                    continue
                seen.add(row["seq"])
                rows.append(row)
        for row in rows:
            title, posted = row["title"], row["date"]
            low = title.lower()
            if target == "edu":
                if not (any(k in low for k in DGU_SEMI_KW) or any(k in title for k in DGU_MONEY_KW)):
                    continue
            # 게시일이 오래된 글은 지난 회차다
            if posted:
                try:
                    if (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days > 90:
                        continue
                except ValueError:
                    pass
            deadline = dgu_deadline(title, posted)
            item = {
                "target": target,
                "marker": f"DGU:{board}:{row['seq']}",
                "title": f"{title[:70]} ({name})" if target == "edu" else title[:90],
                "core_title": title,
                "deadline": deadline,
                "status": "신청중",
                "link": row["url"],
                "note": f"{name} · 게시 {posted or '?'}",
            }
            if target == "scholar":
                body = ""
                try:
                    d = http(row["url"], raw=True)
                    m = re.search(r'<div class="view_cont">(.*?)<div class="view_more">', d, re.S)
                    body = strip_tags(m.group(1))[:1500] if m else ""
                except Exception:
                    pass  # 본문을 못 읽어도 목록 정보만으로 등록한다
                verdict, why = scholar_eligibility(title, body)
                amount = AMOUNT_RE.search(f"{title} {body}")
                item["eligibility"] = verdict
                item["kind"] = scholar_kind(title, body)
                item["amount"] = amount.group(1).replace(" ", "") if amount else ""
                item["qualify"] = why or (body[:180] if body else "게시글 직접 확인")
                if not deadline:
                    item["note"] += " · ⚠️마감일은 게시글 확인 필요"
            out.append(item)

    # 반도체 부트캠프 사업단은 별도 PHP 사이트라 위 CMS 파서가 안 통한다.
    out.extend(from_semibootcamp(today))
    return out


# ---------- 교내 공모전·해커톤 ----------
# 2026-12-18 동국대 하위 사이트 60여 곳의 게시판을 전부 훑어(8월 이후 글 3페이지씩) 공모전·해커톤
# 글이 실제로 올라오는 곳만 골랐다. 반도체 키워드로 거르는 DGU_BOARDS와 달리 여기선
# 공모전 낱말로 거르고, 공모전 DB로 보낸다. 다른 학과 게시판에 올라오는 외부 대회도 참가 가능하다.
DGU_CONTEST_BOARDS = (
    # (표시명, 베이스, 게시판코드, 볼 페이지 수)
    ("본부 알림(추천 공모전)", "https://www.dongguk.edu", "ALLIM", 2),
    ("학사공지", "https://www.dongguk.edu", "HAKSANOTICE", 3),
    ("일반공지", "https://www.dongguk.edu", "GENERALNOTICES", 3),
    # 장학공지는 하루 1~3건씩 올라와 1페이지(20건)면 며칠치밖에 안 보인다(안당학술장학이 2페이지로 밀려 빠진 적 있음)
    ("장학공지", "https://www.dongguk.edu", "JANGHAKNOTICE", 3),
    ("첨단융합대", "https://ai.dongguk.edu", "notice", 2),
    ("첨단융합대 대외활동", "https://ai.dongguk.edu", "notice2", 2),
    ("첨단융합대 행사", "https://ai.dongguk.edu", "notice3", 1),
    ("공과대학", "https://engineer.dongguk.edu", "notice1", 2),
    ("공과대학 학생", "https://engineer.dongguk.edu", "notice2", 1),
    ("정보통신공학 공모전", "https://ice.dongguk.edu", "promotion", 2),
    ("정보통신공학", "https://ice.dongguk.edu", "notice", 2),
    ("공학교육혁신센터", "https://iceed.dongguk.edu", "notice", 2),
    ("산업시스템공학 대외", "https://ise.dongguk.edu", "info", 2),
    ("전자전기공학부", "https://dee.dongguk.edu", "notice1", 2),
    ("전자전기 학부소식", "https://dee.dongguk.edu", "job", 1),
    ("컴퓨터·AI학부", "https://cse.dongguk.edu", "notice", 2),
    ("현장실습지원센터", "https://intern.dongguk.edu", "STU_NOTICE", 1),
    ("창업원", "https://startup.dongguk.edu", "notice", 1),
)
# SW교육원은 학교 CMS가 아닌 자체 게시판(/board/list.do?id=S181)이다.
DGU_SW_BOARD = ("SW교육원", "https://sw.dongguk.edu", "S181")

CONTEST_KW_RE = re.compile(
    r"공모|경진|해커톤|hackathon|아이디어톤|메이커톤|(?<!마라)(?<!보스)[가-힣A-Za-z]{1,8}(?<!마라)톤(?![가-힣])|챌린지|challenge|"
    r"콘테스트|contest|올림피아드|대회|경연", re.I)
# 여러 대회를 한 글에 묶어 올리는 '모음' 글 — 제목엔 대회명이 없어 본문을 줄 단위로 읽는다
DIGEST_RE = re.compile(r"대외활동|공모전\s*(?:정보|모음|소개)|채용\s*및|정보\s*모음|외부\s*(?:행사|프로그램)\s*안내|홍보\s*요청\s*모음")
# 참가 모집이 아닌 글 — 결과·시상·안내문, 자원봉사·교원 대상 행사
CONTEST_NOT_ENTRY_RE = re.compile(
    r"결과|시상식|수상|참가번호|전시장소|심사단|자원봉사|좋은 수업|학술대회|발표회|선정|참배|관왕|우수상|소식\]|"
    r"합격자|면접|입학|시험 일정", re.I)


# ---------- 참가 가능 판정 ----------
# 본인: 동국대 전자전기공학부 학부 재학(3학년, 2027-03부터 4학년), 서울 거주.
ELIG_SEG_RE = re.compile(
    r"(?:참가|응모|지원|신청|모집|참여)\s*(?:대상|자격)|대\s*상\s*[:：]|자\s*격\s*[:：]")
ELIG_YES_RE = re.compile(
    r"대학생|대학\(원\)생|대학·대학원생|대학원생 포함|재학생|휴학생|학부생|누구나|전\s*국민|국민 누구나|"
    r"제한\s*없음|일반인|만\s*1[89]세\s*이상|청년|성인|개발자|관심 있는", re.I)
ELIG_KIDS_RE = re.compile(r"초등|중학생|고등학생|고교생|청소년|어린이|유아|학부모")
ELIG_NO_RE = (
    (re.compile(r"재직자\s*(?:대상|만|한정)|현직자\s*(?:대상|만)"), "재직자 대상"),
    (re.compile(r"대학원생\s*(?:대상|만|한정)|석·?박사\s*과정\s*(?:대상|만)"), "대학원생 대상"),
    (re.compile(r"교원|교직원|교수\s*대상|예비교원"), "교원 대상"),
    (re.compile(r"(?:외국인\s*)?유학생\s*(?:대상|만|한정)"), "유학생 대상"),
    (re.compile(r"졸업생\s*(?:대상|만|한정)|졸업자\s*(?:대상|만)"), "졸업생 대상"),
)
# 다른 학과 한정 — 학과명이 붙은 재학생 조건. 본인 소속이면 통과.
ELIG_DEPT_RE = re.compile(r"([가-힣·]{2,15}(?:학과|학부|전공))\s*(?:재학생|학생|소속)")
# 특정 소속·이수자만 — 동아리·센터·사업단 소속, 다전공·부전공 이수자
ELIG_MEMBER_RE = re.compile(
    r"[가-힣A-Za-z0-9 ]{0,20}(?:동아리|센터|사업단|교육원|프로그램)\s*(?:소속|참여|수료)\s*(?:학생|자)|"
    r"(?:다전공|복수전공|부전공|연계전공|융합전공)[^.]{0,25}이수")
# 다른 학교 학생만 — 'OO대학교 학생 누구나'. 바로 뒤에 '우대'가 붙으면 자격이 아니다.
ELIG_CONSORTIUM_RE = re.compile(r"공유대학|참여\s*대학|컨소시엄\s*(?:소속|참여)|협약\s*대학")
ELIG_SCHOOL_RE = re.compile(r"([가-힣]{2,10}(?:대학교|대))\s*(?:학생|재학생|학부생|구성원)(?![^.\n]{0,8}우대)")
ELIG_AGE_RE = re.compile(r"만\s*(\d{2})\s*세\s*(?:이하|미만)")
ELIG_GRAD_RE = re.compile(r"졸업예정자|졸업생|미취업")
MY_DEPTS = ("전자전기", "전자공학", "전기공학", "첨단융합", "공과대학", "공대")
ELIG_REGION_RE = re.compile(
    r"((?:부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|충청|전북|전남|전라|경북|경남|경상|제주|"
    r"[가-힣]{2,4}(?:시|군|도))\s*(?:소재|거주|지역)\s*(?:대학|대학생|청년|주민)?)")


def contest_eligibility(title, body):
    """('가능'|'확인필요'|'대상아님', 근거). 근거는 사람이 보고 다시 판단할 수 있게 원문 조각을 남긴다.

    참가대상 문단이 있으면 거기만 본다(본문 다른 곳의 '청소년'·'교원'이 오판을 만든다).
    포스터 이미지만 올린 글은 본문이 비어 '확인필요'로 남는다 — 추측으로 채우지 않는다."""
    segs = [body[m.start():m.start() + 160] for m in ELIG_SEG_RE.finditer(body)][:3]
    scope = " / ".join(segs) if segs else f"{title} {body[:1500]}"
    clue = (segs[0] if segs else "").strip()[:120]
    for rx, why in ELIG_NO_RE:
        if rx.search(scope) and not ELIG_YES_RE.search(scope):
            return "대상아님", f"{why}: {clue or title[:60]}"
    if ELIG_KIDS_RE.search(title) and not ELIG_YES_RE.search(scope):
        return "대상아님", "초·중·고 대상"
    if segs and ELIG_KIDS_RE.search(scope) and not ELIG_YES_RE.search(scope):
        return "대상아님", f"초·중·고 대상: {clue}"
    school = ELIG_SCHOOL_RE.search(scope)
    if school and "동국" not in school.group(1):
        return "대상아님", f"타교 한정({school.group(0).strip()[:30]})"
    age = ELIG_AGE_RE.search(scope)
    if age and int(age.group(1)) <= 25:
        return "확인필요", f"나이 제한(만 {age.group(1)}세 이하)"
    if ELIG_GRAD_RE.search(scope) and not re.search(r"재학|대학생|대학\(원\)생|학부생", scope):
        return "확인필요", f"졸업(예정)자·미취업 대상 추정: {clue[:60]}"
    if ELIG_CONSORTIUM_RE.search(f"{title} {scope}"):
        return "확인필요", "참여대학(컨소시엄) 한정 가능성 — 동국대 포함 여부 확인"
    member = ELIG_MEMBER_RE.search(scope)
    if member:
        return "확인필요", f"{member.group(0).strip()[:40]} 한정"
    dept = ELIG_DEPT_RE.search(f"{title} {scope}")
    if dept and not any(k in dept.group(1) for k in MY_DEPTS) and "무관" not in scope:
        return "확인필요", f"학과 한정 추정({dept.group(1)})"
    region = ELIG_REGION_RE.search(scope)
    if region and "서울" not in scope and "전국" not in scope:
        return "확인필요", f"지역 한정 추정({region.group(1).strip()})"
    if ELIG_YES_RE.search(scope):
        return "가능", clue or ELIG_YES_RE.search(scope).group(0)
    if not body.strip():
        return "확인필요", "본문 없음(포스터 이미지) — 게시글 확인"
    return "확인필요", "참가대상 문구 없음 — 게시글 확인"


def dgu_body(url, title):
    """교내 게시글 본문. 대부분 view_cont 안에 있고, 컴퓨터·AI학부처럼 없으면 제목 뒤 텍스트를 쓴다."""
    return dgu_body_from(http(url, raw=True), title)


def dgu_body_from(d, title):
    m = re.search(r'<div class="view_cont">(.*?)<div class="view_more">', d, re.S)
    if m:
        return strip_tags(m.group(1))[:3000]
    txt = strip_tags(re.sub(r"<script.*?</script>|<style.*?</style>", " ", d, flags=re.S))
    i = txt.find(title[:20])
    return txt[i + len(title): i + len(title) + 3000] if i >= 0 else ""


# 본문 속 마감: '접수기간: 2026. 11. 26 ~ 12. 24', '마감 2027.01.10' 같은 형식
BODY_DEADLINE_RE = re.compile(
    r"(?:접수|신청|제출|모집|응모|참가|마감|공모\s*기간)[^0-9]{0,25}?"
    r"(?:(20\d\d)\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})"
    r"(?:[^~∼～\-]{0,25}?[~∼～\-]\s*(?:(20\d\d)\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2}))?")


def body_deadline(body, posted):
    """본문에서 접수 마감(기간이면 끝 날짜)을 뽑는다. 게시일보다 앞서거나 1년 넘게 먼 값은 버린다."""
    floor = posted
    if not posted:  # 게시일 없는 목록(일부 학과) — 오늘 기준, 지난 마감도 읽어 걸러내게 60일 전까지 허용
        posted = datetime.now(KST).strftime("%Y-%m-%d")
        floor = (datetime.now(KST) - timedelta(days=60)).strftime("%Y-%m-%d")
    py, pm = int(posted[:4]), int(posted[5:7])
    for m in BODY_DEADLINE_RE.finditer(body):
        y, mo, d = (m.group(4), m.group(5), m.group(6)) if m.group(5) else (m.group(1), m.group(2), m.group(3))
        mo, d = int(mo), int(d)
        year = int(y) if y else (py + 1 if mo < pm - 6 else py)
        try:
            dt = datetime(year, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            continue
        if floor <= dt <= f"{py + 1}-{posted[5:]}":
            return dt
    return ""


def dgu_sw_rows(pages):
    name, base, bid = DGU_SW_BOARD
    rows = []
    for page in range(1, pages + 1):
        raw = http(f"{base}/board/list.do?id={bid}&page={page}", raw=True)
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw, re.S):
            a = re.search(r'view\.do\?id=%s&(?:amp;)?seq=(\d+)"[^>]*>(.*?)</a>' % bid, tr, re.S)
            dt = re.search(r'<td class="date">\s*(20\d\d-\d\d-\d\d)', tr)
            if a:
                rows.append({"seq": a.group(1), "title": strip_tags(a.group(2)), "date": dt.group(1) if dt else "",
                             "url": f"{base}/board/view.do?id={bid}&seq={a.group(1)}"})
    return rows


CONTEST_BOARDS_JSON = os.path.join(os.path.dirname(__file__), "..", "data", "contest_boards.json")


def contest_boards():
    """감시할 교내 게시판 = 자동 탐색 목록(discover_boards.py가 매주 갱신) ∪ 고정 목록.

    고정 목록은 탐색 기간(120일)에 공모전 글이 없었어도 놓치면 안 되는 곳(본인 학부·단대 등)이다."""
    out = {}
    for name, base, code, pages in DGU_CONTEST_BOARDS:
        out[(base, code)] = (name, base, "cms", code, pages)
    out[(DGU_SW_BOARD[1], DGU_SW_BOARD[2])] = (DGU_SW_BOARD[0], DGU_SW_BOARD[1], "sw", DGU_SW_BOARD[2], 1)
    try:
        for b in json.load(open(CONTEST_BOARDS_JSON, encoding="utf-8"))["boards"]:
            out.setdefault((b["base"], b["code"]), (f"{b['host']}/{b['code']}", b["base"], b["kind"], b["code"], 2))
    except (OSError, ValueError, KeyError) as e:
        print(f"[교내공모전] 자동 탐색 목록 없음 — 고정 목록만 씀 ({type(e).__name__})", file=sys.stderr)
    return list(out.values())


def digest_items(row, name, today):
    """모음 글 본문을 줄로 쪼개 대회 줄마다 항목을 만든다. 링크가 있으면 그 링크를 쓴다."""
    try:
        raw = http(row["url"], raw=True)
    except Exception:
        return []
    m = re.search(r'<div class="view_cont">(.*?)<div class="view_more">', raw, re.S) or \
        re.search(r'id="bo_v_con"[^>]*>(.*?)</section>', raw, re.S)
    if not m:
        return []
    out = []
    for line in re.split(r"<br\s*/?>|</p>|</li>|</div>|\n", m.group(1)):
        t = strip_tags(line)
        if len(t) < 6 or not CONTEST_KW_RE.search(t) or CONTEST_NOT_ENTRY_RE.search(t):
            continue
        url = re.search(r"https?://[^\s<>\"']+", line) or re.search(r'href="(https?://[^"]+)"', line)
        title = re.sub(r"https?://\S+", "", t).strip(" -·•▶◆■□○")[:100]
        deadline = dgu_deadline(title, row["date"])
        if deadline and deadline < today:
            continue
        verdict, why = contest_eligibility(title, title)
        out.append({
            "target": "contest",
            "marker": f"DGU:{row['url'].split('//')[1]}#{abs(hash(title)) % 10**8}",
            "title": title,
            "core_title": re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()[:100],
            "deadline": deadline,
            "status": "접수중",
            "link": url.group(1) if url and url.groups() else (url.group(0) if url else row["url"]),
            "origin": "교내",
            "eligibility": verdict,
            "note": f"교내 {name} 모음 글({row['date']}) · 참가 {verdict}: {why} · 원글 {row['url']}",
        })
    return out


def campus_scholar(row, name, today, seen_title):
    """교내 게시판의 장학 글 하나 → 장학 항목. 본문에서 마감·자격·금액을 읽는다."""
    title, posted = row["title"], row["date"]
    if posted and (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days > 75:
        return None
    key = "S" + norm(re.sub(r"\(.*?\)|\[.*?\]|(?:신청|선발|모집)?\s*안내\s*$", "", title))
    if key in seen_title:  # 장학공지·단대 공지에 같은 글이 겹쳐 올라온다
        return None
    seen_title.add(key)
    try:
        raw = http(row["url"], raw=True)
        body = dgu_body_from(raw, title)
        if len(body.strip()) < 200 and "/article/" in row["url"]:
            # 외부 재단 [홍보] 글은 본문이 비고 공고문이 첨부로만 온다 → 첨부(hwp·pdf)를 읽는다
            body = f"{body}\n{attachments.notice_text(raw, row['url'].split('/article/')[0])}"
        time.sleep(0.2)
    except Exception:
        body = ""
    deadline = dgu_deadline(title, posted) or body_deadline(title, "") or body_deadline(body, posted)
    if deadline and deadline < today:
        return None
    if not deadline and posted and (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days > 45:
        return None
    verdict, why = scholarships.campus_judge(title, body)
    if name.startswith("gs/") or "대학원" in name:  # 대학원 게시판(gs.dongguk.edu) 장학은 대학원생 대상
        verdict, why = "대상아님", f"대학원 게시판({name}) 장학"
    amount = AMOUNT_RE.search(f"{title} {body}")
    region = verdict == "연고필요"
    kind = scholar_kind(title, body)
    if kind == "지역연고" and not region:  # 예전 낱말 판정(거주·출신)이 일반 공고까지 지역으로 찍던 것 보정
        kind = "교외재단" if "[홍보]" in title or "재단" in title else "교내"
    return {
        "target": "scholar",
        "marker": f"DGU:{row['url'].rstrip('/').split('/')[-3] if '/article/' in row['url'] else name}:{row['seq']}",
        "title": title[:120],
        "core_title": re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()[:120],
        "deadline": deadline,
        "status": "신청중",
        "link": row["url"],
        "eligibility": verdict,
        "kind": kind,
        "amount": amount.group(1).replace(" ", "") if amount else "",
        "qualify": why + (f" | {body[:300]}" if body else " | 본문 없음(첨부·이미지) — 게시글 확인"),
        "note": " · ".join(x for x in (f"교내 {name}", f"게시 {posted}" if posted else "",
                                       "" if deadline else "⚠️마감일은 게시글 확인 필요") if x),
    }


def campus_opportunity(row, name, today, seen_title, which):
    """교내 게시판의 인턴·현장실습(which='intern') 또는 기술교육('edu') 글 하나 → 항목."""
    op = opportunities
    title, posted = row["title"], row["date"]
    if posted and (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days > 60:
        return None
    bare = re.sub(r"^\s*(?:\[[^\]]*\]\s*)+", "", title)
    # 회사명 괄호도 본다 — '[BGF리테일] 채용연계형 인턴'은 본문 직무가 아니라 회사가 비기술이다
    if op.NON_TECH_RE.search(bare) or op.NON_TECH_RE.search(" ".join(re.findall(r"\[([^\]]*)\]", title))):
        return None
    general = re.search(r"현장실습|일경험|일학습병행", title)  # 학교 현장실습 모집은 분야 무관하게 받는다
    key = which[0].upper() + norm(re.sub(r"\(.*?\)|\[.*?\]|(?:신청|선발|모집)?\s*안내\s*$", "", title))
    if key in seen_title:
        return None
    seen_title.add(key)
    try:
        raw = http(row["url"], raw=True)
        body = dgu_body_from(raw, title)
        if len(body.strip()) < 200 and "/article/" in row["url"]:
            body = f"{body}\n{attachments.notice_text(raw, row['url'].split('/article/')[0])}"
        time.sleep(0.2)
    except Exception:
        body = ""
    # 인턴은 학과·단대 게시판이 이미 공학 쪽으로 걸러 올린 글이라 비기술 직무만 뺀다(본문이 이미지인 공고가 많다).
    # 교육은 인문 특강·자격증 특강이 섞여 기술 근거를 요구한다.
    if which == "edu" and not general and not op.tech(title) and len(op.TECH_RE.findall(body[:2000])) < 3:
        return None
    deadline = dgu_deadline(title, posted) or body_deadline(title, "") or body_deadline(body, posted)
    if deadline and deadline < today:
        return None
    if not deadline and posted and (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days > 45:
        return None
    verdict, why = op.judge(title, body)
    board = row["url"].rstrip("/").split("/")[-3] if "/article/" in row["url"] else name
    base = {
        "marker": f"DGU:{board}:{row['seq']}",
        "core_title": re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()[:120],
        "deadline": deadline,
        "status": "신청중",
        "link": row["url"],
        "eligibility": verdict,
    }
    tail = (f"교내 {name}", f"게시 {posted}" if posted else "", "" if deadline else "⚠️마감일은 게시글 확인 필요")
    if which == "intern":
        org = re.match(r"^\s*\[([^\]]+)\]", title)
        return {**base, "target": "intern", "title": title[:150],
                "org": org.group(1) if org else name, "kind": op.intern_kind(f"{title} {body[:800]}"),
                "field": "교내", "qualify": why + (f" | {body[:300]}" if body else " | 본문 없음 — 게시글 확인"),
                "note": " · ".join(x for x in tail if x)}
    return {**base, "target": "edu", "title": f"{title[:100]} (교내 {name})",
            "note": " · ".join(x for x in (*tail, f"해당 {verdict}: {why}") if x)}


def from_dgu_contests(today):
    """교내 게시판의 공모전·해커톤 — 학교 주최 대회와 학교가 퍼 온 외부 대회 모두."""
    import discover_boards as disc  # 목록 파서 세 형식(cms·gnu·sw)을 같이 쓴다
    out, seen_title = [], set()
    for name, base, kind, board, pages in contest_boards():
        rows, seen = [], set()
        try:
            for page in range(1, pages + 1):
                got = disc.PARSERS[kind](http(disc.list_url(kind, base, board, page), raw=True), base, board)
                if not got:
                    break
                rows += got
        except Exception as e:
            print(f"[교내공모전] {name} 접속 실패: {type(e).__name__} {e}", file=sys.stderr)
        for row in rows:
            row["title"] = re.sub(r"^(?:일반|학사|공지|행사|장학|취업|기타)\s+", "", row["title"])  # 목록의 분류 머리말
            title, posted = row["title"], row["date"]
            if row["seq"] in seen or CONTEST_NOT_ENTRY_RE.search(title):
                continue
            seen.add(row["seq"])
            fresh = posted and (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days <= 45
            if not CONTEST_KW_RE.search(title):
                # 인턴·현장실습·기술교육 글도 같은 게시판에 올라온다 — 예전엔 반도체 낱말이 있는 글만 받았다
                which = ("intern" if opportunities.intern_title(title)
                         else "edu" if opportunities.edu_title(title) else None)
                if which:
                    it = campus_opportunity(row, name, today, seen_title, which)
                    if it:
                        out.append(it)
                    continue
            if (not CONTEST_KW_RE.search(title) and scholarships.SCHOLAR_TITLE_RE.search(title)
                    and not scholarships.SCHOLAR_NOT_RE.search(title)):
                it = campus_scholar(row, name, today, seen_title)
                if it:
                    out.append(it)
                continue
            if not CONTEST_KW_RE.search(title):
                if DIGEST_RE.search(title) and fresh:
                    out.extend(digest_items(row, name, today))
                continue
            if posted and (datetime.now(KST).date() - datetime.strptime(posted, "%Y-%m-%d").date()).days > 75:
                continue
            key = norm(re.sub(r"\(.*?\)|【.*?】|\[.*?\]|(?:시행|개최|모집)?\s*안내\s*$", "", title))
            if key in seen_title:  # 같은 글이 여러 게시판에 올라온다(학사공지·단대 공지)
                continue
            seen_title.add(key)
            try:
                body = dgu_body(row["url"], title)
                time.sleep(0.2)
            except Exception:
                body = ""
            # 제목 속 마감은 게시일과 상관없이 먼저 읽는다(게시일을 잘못 읽는 학과 목록이 있다)
            deadline = dgu_deadline(title, posted) or body_deadline(title, "") or body_deadline(body, posted)
            if deadline and deadline < today:
                continue
            if not deadline and posted and (datetime.now(KST).date()
                                            - datetime.strptime(posted, "%Y-%m-%d").date()).days > 45:
                continue  # 마감을 못 읽은 오래된 글 — 지난 회차일 가능성이 높다
            verdict, why = contest_eligibility(title, body)
            clean = re.sub(r"^【추천 공모전】\s*|^공모전\s*", "", title).strip()
            out.append({
                "target": "contest",
                "marker": f"DGU:{board}:{row['seq']}",
                "title": clean[:120],
                "core_title": re.sub(r"\(.*?\)|\[.*?\]", "", clean).strip()[:120],
                "deadline": deadline,
                "status": "접수중",
                "link": row["url"],
                "origin": "교내",
                "eligibility": verdict,
                "note": " · ".join(x for x in (
                    f"교내 {name}", f"게시 {posted}" if posted else "",
                    f"참가 {verdict}: {why}",
                    "" if deadline else "⚠️마감일은 게시글 확인 필요",
                ) if x),
            })
    return out


# ---------- 씽유 공모전 ----------
# 목록은 ajax_contestList.asp가 HTML 조각으로 준다. 서버 필터로 접수중(serstatus=1)·대학(원)생(sertarget=0)만,
# 분야는 IT/SW(5) 전부 + 아이디어(0)·학술(3)은 기술 키워드가 있는 것만.
# IT/SW 분야에 교육·국비과정 광고가 섞여 올라온다 — 대회가 아니다
THINKYOU_NOT_CONTEST_RE = re.compile(r"국비|기초교육|교육생|교육과정|제작과정|과정\s*\d*기|수강|무료\s*교육|부트캠프")
THINKYOU_LIST = "https://thinkyou.co.kr/contest/ajax_contestList.asp"


def from_thinkyou(today):
    out, seen = [], set()
    for field in (5, 0, 3):
        for page in (1, 2):
            req = urllib.request.Request(
                THINKYOU_LIST,
                data=(f"page={page}&serstatus=1&seritem=&searchstr=&serfield={field}&sertarget=0"
                      f"&serprizeMoney=&serdivision=").encode(),
                headers={"User-Agent": UA, "Referer": "https://thinkyou.co.kr/contest/",
                         "Content-Type": "application/x-www-form-urlencoded"})
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read().decode("utf-8", "ignore")
            rows = re.findall(r'href="/contest/(\d+)/[^"]*">\s*<dl>\s*<dt><h3>(.*?)</h3></dt>\s*<dd>(.*?)</dd>'
                              r'.*?<div class="etc">([^<]*)</div>', raw, re.S)
            if not rows:
                break
            for cid, title, org, period in rows:
                title, org = strip_tags(title), strip_tags(org).replace("주최 :", "").strip()
                if cid in seen or any(k in title for k in WEVITY_SKIP_TITLE):
                    continue
                seen.add(cid)
                if field != 5 and (not TECH_CONTEST_RE.search(title) or NON_DEV_RE.search(title)):
                    continue
                if NON_DEV_RE.search(title) or CAMPUSPICK_NON_DEV_RE.search(title) or THINKYOU_NOT_CONTEST_RE.search(title):
                    continue
                d = re.findall(r"(\d\d)-(\d\d)-(\d\d)", period)
                deadline = f"20{d[-1][0]}-{d[-1][1]}-{d[-1][2]}" if d else ""
                if deadline and deadline < today:
                    continue
                try:
                    body = strip_tags(re.sub(r"<script.*?</script>|<style.*?</style>", " ",
                                             fetch(f"https://thinkyou.co.kr/contest/{cid}/"), flags=re.S))
                    body = body[body.find(title[:15]):][:5000]
                    time.sleep(0.3)
                except Exception:
                    body = ""
                verdict, why = contest_eligibility(title, body)
                if verdict == "확인필요" and why.startswith(("참가대상 문구 없음", "본문 없음")):
                    verdict, why = "가능", "씽유 응모대상 분류 '대학(원)생'"
                out.append({
                    "target": "contest",
                    "marker": f"THINKYOU:{cid}",
                    "title": title[:120],
                    "core_title": title[:120],
                    "deadline": deadline,
                    "status": "접수중",
                    "link": f"https://thinkyou.co.kr/contest/{cid}/",
                    "origin": "외부",
                    "eligibility": verdict,
                    "note": " · ".join(x for x in (
                        "씽유", f"주최 {org}" if org else "", f"접수 {period.strip()}",
                        f"참가 {verdict}: {why}",
                    ) if x),
                })
    return out


# ---------- 직접 추가한 공고 채우기 ----------
# 메일·단톡·SNS로만 돈 공고는 어떤 수집기도 못 본다(2026-12-18 파밍톤·퀀텀브릿지 해커톤).
# 그래서 공모전 DB에 '링크'만 붙여 넣으면 다음 실행 때 페이지를 읽어 나머지 칸을 채운다.
# 출처는 '직접'으로 남겨, 수집기가 놓친 공고의 기록이 되게 한다(discover_boards가 매주 도메인별로 집계).
def page_text(url):
    if "instagram.com/" in url:
        # 공개 게시물은 메신저 링크 미리보기용 og 태그에 본문이 통째로 들어 있다(사람이 넣은 링크에만 쓴다)
        req = urllib.request.Request(url, headers={"User-Agent": "facebookexternalhit/1.1"})
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode("utf-8", "ignore")
        og = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', raw)
        cap = html.unescape(og.group(1)) if og else ""
        first = re.search(r'"\s*([^\n"]+)', cap)  # '계정 on Instagram: "제목 줄' → 첫 줄
        name = first.group(1).strip(" 🌱📢✨") if first else ""
        return name, cap
    if "linkareer.com/activity/" in url:
        aid = re.search(r"activity/(\d+)", url)
        if aid:
            return "", linkareer_body(aid.group(1))
    raw = fetch(url)
    title = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S)
    og = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', raw)
    m = re.search(r'<div class="view_cont">(.*?)<div class="view_more">', raw, re.S)
    body = strip_tags(re.sub(r"<script.*?</script>|<style.*?</style>", " ", m.group(1) if m else raw, flags=re.S))
    name = html.unescape((og.group(1) if og else (title.group(1) if title else ""))).strip()
    name = re.sub(r"\s*[|｜]\s*[^|｜]{1,25}$", "", name)  # '대회명 | 씽유' 같은 사이트 꼬리
    return name, body[:6000]


def enrich_manual_contests(today):
    done = []
    for r in query_all(CONTEST_DB):
        p = r["properties"]
        link = (p.get("링크") or {}).get("url") or ""
        if not link or (p.get("참가") or {}).get("select"):
            continue
        name = "".join(x["plain_text"] for x in p["대회명"]["title"]).strip()
        try:
            page_name, body = page_text(link)
        except Exception as e:
            page_name, body = "", ""
            print(f"[직접추가] 페이지 못 읽음: {link} ({type(e).__name__})", file=sys.stderr)
        title = name or page_name or link
        verdict, why = contest_eligibility(title, body)
        props = {"참가": {"select": {"name": verdict}}, "출처": {"select": {"name": "직접"}}}
        if not name:
            props["대회명"] = {"title": [{"text": {"content": title[:200]}}]}
        if not (p.get("접수마감") or {}).get("date"):
            dl = dgu_deadline(title, today) or body_deadline(f"{title} {body}", "")
            if dl:
                props["접수마감"] = {"date": {"start": dl}}
        if not (p.get("상태") or {}).get("select"):
            props["상태"] = {"select": {"name": "접수중"}}
        note = "".join(x["plain_text"] for x in p["주요 일정"]["rich_text"])
        props["주요 일정"] = {"rich_text": [{"text": {"content": (
            f"직접 추가 · 참가 {verdict}: {why}" + (f" · {note}" if note else ""))[:2000]}}]}
        if not DRY:
            notion(f"/pages/{r['id']}", method="PATCH", data={"properties": props})
        done.append((title, verdict))
    return done


# ---------- 캠퍼스픽 공모전 ----------
# 앱 API가 로그인 없이 열린다(target=1 공모전). 최신 등록순이라 앞 200건이면 접수중 대부분을 덮는다.
# 캠퍼스픽은 'AI'가 붙은 영상·디자인·창작 공모전이 많아 위비티보다 한 겹 더 거른다
CAMPUSPICK_NON_DEV_RE = re.compile(r"필름|콘텐츠|디자인|design|music|video|부동산|브랜드|창작|음악|음원|그림|미술|문학|글쓰기|요리", re.I)
CAMPUSPICK_API = "https://api2.campuspick.com/find/activity/list"


def from_campuspick(today):
    out = []
    for offset in (0, 100):
        req = urllib.request.Request(
            CAMPUSPICK_API, data=f"target=1&limit=100&offset={offset}".encode(),
            headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=25) as r:
            acts = json.loads(r.read().decode())["result"]["activities"]
        for a in acts:
            title = html.unescape(a.get("title") or "").strip()
            end = a.get("endDate") or ""
            if not title or (end and end < today) or "모집 마감" in title:
                continue
            if any(k in title for k in WEVITY_SKIP_TITLE):
                continue
            if not TECH_CONTEST_RE.search(title) or NON_DEV_RE.search(title) or CAMPUSPICK_NON_DEV_RE.search(title):
                continue
            verdict, why = contest_eligibility(title, title)
            out.append({
                "target": "contest",
                "marker": f"CAMPUSPICK:{a['id']}",
                "title": title[:120],
                "core_title": re.sub(r"\[.*?\]|【.*?】|「|」", "", title).strip()[:120],
                "deadline": end,
                "status": "접수중",
                "link": f"https://www.campuspick.com/contest/view?id={a['id']}",
                "origin": "외부",
                "eligibility": verdict,
                "note": " · ".join(x for x in (
                    "캠퍼스픽", f"주최 {a['company']}" if a.get("company") else "",
                    f"마감 {end}" if end else "⚠️마감일 직접 확인 필요",
                    f"참가 {verdict}: {why}",
                ) if x),
            })
    return out


# 반도체 인재양성 부트캠프 사업단 — SK하이닉스 커리큘럼·산학강좌·개별연구가 여기 뜬다.
# 학교 CMS가 아니라 자체 PHP 게시판(테이블형 + 갤러리형)이라 파서를 따로 둔다.
SEMIBOOT = "https://semibootcamp.dongguk.edu"


def from_semibootcamp(today):
    out = []
    # 공지사항 — 테이블형
    try:
        raw = http(f"{SEMIBOOT}/community/notice.php", raw=True)
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw, re.S):
            a = re.search(r'href="([^"]*idx=(\d+)[^"]*)"', tr)
            if not a:
                continue
            title = strip_tags(re.sub(r'<td class="[^"]*">\s*(공지|\d+)\s*</td>', "", tr, count=1))
            title = re.sub(r"^(공지|\d+)\s*", "", title)
            title = re.sub(r"\s*관리자\s*20\d\d-\d\d-\d\d.*$", "", title).replace("\\'", "'").strip()
            date = re.search(r"(20\d\d-\d\d-\d\d)", tr)
            if not title:
                continue
            if date and (datetime.now(KST).date() - datetime.strptime(date.group(1), "%Y-%m-%d").date()).days > 60:
                continue  # 상단 고정 공지(3월 마이크로디그리 안내 등)가 계속 다시 올라온다
            out.append({
                "target": "edu",
                "marker": f"SEMIBOOT:notice:{a.group(2)}",
                "title": f"{title[:70]} (반도체 부트캠프)",
                "core_title": title,
                "deadline": dgu_deadline(title, date.group(1) if date else ""),
                "status": "신청중",
                "link": SEMIBOOT + "/community/notice.php" + a.group(1).split("notice.php")[-1],
                "note": f"반도체 부트캠프 공지 · 게시 {date.group(1) if date else '?'}",
            })
    except Exception as e:
        print(f"[부트캠프] 공지 실패: {type(e).__name__} {e}", file=sys.stderr)

    # 모집프로그램 — 갤러리형(썸네일 + title 속성)
    try:
        raw = http(f"{SEMIBOOT}/program/list.php", raw=True)
        for m in re.finditer(r'<a href="([^"]*idx=(\d+)[^"]*)" title="([^"]*)"', raw):
            # 사이트가 'embed' 같은 문자열을 'em<x>bedded'로 필터링해 내보낸다
            title = re.sub(r"<[a-z]>", "", html.unescape(m.group(3))).replace("\\'", "'").strip()
            if not title:
                continue
            # 갤러리엔 날짜가 없어 지난 회차가 계속 남는다. 정리하면 다음 실행에 다시 들어오므로
            # 수집 단계에서 지난 시즌·지난 접수기간을 거른다.
            ty = re.search(r"(20\d\d)\s*(?:년|학년도)", title)  # 게시일이 없어 제목의 연도로 마감 연도를 잡는다
            dl = dgu_deadline(title, f"{ty.group(1)}-01-01" if ty else "")
            y = SEASON_RE.search(title)
            ev = re.search(r"\((\d{1,2})\.\s*(\d{1,2})\.", title) if "특강" in title else None
            if ev:  # 특강은 '(11. 9. 오후5시)'처럼 행사일만 적는다 — 올해 그 날이 지났으면 지난 글
                dl = dl or f"{today[:4]}-{int(ev.group(1)):02d}-{int(ev.group(2)):02d}"
            if (dl and dl < today) or (y and (int(y.group(1)) < int(today[:4])
                                               or (int(y.group(1)) == int(today[:4]) and today[5:7] >= "09"))):
                continue
            out.append({
                "target": "edu",
                "marker": f"SEMIBOOT:program:{m.group(2)}",
                "title": f"{title[:70]} (반도체 부트캠프 모집)",
                "core_title": title,
                "deadline": "",
                "status": "신청중",
                "link": SEMIBOOT + "/program/list.php" + m.group(1).split("list.php")[-1],
                "note": _expire("반도체 부트캠프 모집프로그램 · ⚠️신청기간은 상세 확인", 60),
            })
    except Exception as e:
        print(f"[부트캠프] 모집프로그램 실패: {type(e).__name__} {e}", file=sys.stderr)
    return out


# ---------- 마감일 없는 '발견' 항목의 자동 만료 ----------
# 뉴스 기사·게시판 글은 신청마감이 없다. 그대로 두면 노션에 영구히 쌓여
# cleanup_expired가 손대지 못한다(날짜를 모르면 보존이 원칙이라서).
# 그래서 발견 시점 기준 유효기간을 메모에 심고, 정리 단계가 그것도 만료로 본다.
EXPIRE_RE = re.compile(r"\[EXPIRE:(\d{4}-\d{2}-\d{2})\]")


def _age_days(dstr):
    """게시일이 며칠 지났는지. 파싱 실패면 None."""
    try:
        d = datetime.strptime(dstr[:10].replace(".", "-"), "%Y-%m-%d").date()
    except ValueError:
        return None
    return (datetime.now(KST).date() - d).days


def _expire(base, days):
    try:
        d = datetime.strptime(base[:10].replace(".", "-"), "%Y-%m-%d").date()
    except ValueError:
        d = datetime.now(KST).date()
    return f"[EXPIRE:{(d + timedelta(days=days)).strftime('%Y-%m-%d')}]"


# ---------- 프로그램 유형 분류 ----------
# 기존 '분야'(공정/설계)는 내용 축이고, 이건 '어떤 형태의 기회인가' 축이다.
# 앞에 있는 규칙이 이긴다 — 'SK하이닉스 반도체 계약학과'는 기업이 아니라 계약학과다.
PROGRAM_TYPES = (
    ("대학 계약학과·학위과정", ("계약학과", "채용조건형", "채용연계형 학과", "학·석사", "석박사",
                          "석사과정", "학위과정", "특성화대학", "전공트랙", "연계전공")),
    ("정부 지원 프로그램", ("산업통상", "과기정통부", "중기부", "고용노동부", "국비", "정부지원",
                      "인력양성사업", "국가장학", "K-반도체", "특성화", "훈련과정")),
    ("부트캠프·단기 아카데미", ("부트캠프", "아카데미", "캠프", "집중과정", "단기과정", "스쿨",
                        "워크숍", "워크샵", "하계", "동계", "단기")),
    ("기업 주관 교육과정", ("채용연계", "채용 연계", "sk하이닉스", "삼성", "커리큘럼", "산학",
                     "인턴", "현장실습", "기업")),
)
DEFAULT_TYPE = "일반 교육과정"


AUDIENCE_RE = re.compile(r"([^·]*(?:대상|비재직자|재직자|학부생|대학원생|고교생)[^·]*)")


# 원본 페이지 문장을 잘라 온 탓에 조사로 시작하는 파편('대상: 으로 하는 교육입니다')이
# 섞인다. 그런 값은 정보가 아니라 파싱 실패라 요약에 내보내지 않는다.
BROKEN_AUDIENCE = re.compile(r"대상\s*:?\s*(으?로|을|를|이|가|은|는)\s")


def audience(note):
    """메모에 소스가 적어둔 신청대상 문구를 뽑는다. 없으면 추측하지 않는다."""
    m = AUDIENCE_RE.search(note)
    if not m:
        return "확인 필요"
    text = " ".join(m.group(1).split())
    return "확인 필요" if BROKEN_AUDIENCE.search(text) else text[:60]


def program_type(title, note=""):
    t = f"{title} {note}".lower()
    for label, keys in PROGRAM_TYPES:
        if any(k.lower() in t for k in keys):
            return label
    return DEFAULT_TYPE


# ---------- 기업 뉴스룸 (워드프레스 REST API) ----------
# 새 교육 프로그램은 공고 게시판보다 뉴스룸에 먼저 뜬다(반도체 커리큘럼·hy-스쿨·계약학과 모두).
# SK하이닉스 뉴스룸은 wp-json이 열려 있어 HTML 파싱 없이 검색어로 바로 긁힌다(2026-09-02 확인).
# ※ 삼성전자 뉴스룸(news.samsung.com/kr)은 Akamai가 wp-json·검색을 403으로 막아 미추가.
# 숏폼·유튜브·인스타·미디어 카테고리는 '찐천재특) 반도체 계약학과 감?' 같은 홍보 카드뉴스라
# 프로그램 정보가 없다. 정식 기사(PRESS·STORY·TECH&AI)만 남기려고 ID로 제외한다.
SKHY_EXCLUDE = "1904,95,96,93,94"  # shorts, youtube, instagram, media-library, media
NEWSROOMS = (
    ("SK하이닉스 뉴스룸", "SKHY", "https://news.skhynix.co.kr/wp-json/wp/v2/posts", SKHY_EXCLUDE),
)
# 프로그램명을 고정 검색하면 새 프로그램을 놓친다. 유형 키워드로 넓게 훑는다.
NEWS_QUERIES = ("반도체 교육", "인재양성", "인력양성", "계약학과", "아카데미", "부트캠프", "채용연계")
# 기사는 마감이 없어 오래된 글이 걸리면 계속 남는다. 최근 1년만 본다 —
# 반년으로 잡으면 작년 가을 개설된 계약학과처럼 '지금 모집 중인 프로그램'을 놓친다.
NEWS_MAX_AGE = 365
# 검색이 넓은 만큼 제목으로 한 번 더 거른다('상공의 날 포상'이 계약학과 검색에 걸린다).
NEWS_KEYWORDS = ("교육", "양성", "아카데미", "계약학과", "스쿨", "커리큘럼", "부트캠프",
                 "채용연계", "채용 연계", "인재", "강의", "실습", "장학", "산학", "커리어")


def from_newsrooms(today):
    """기업 뉴스룸에서 교육·인재양성 기사만 골라낸다.

    기사는 신청 공고가 아니라 '이런 프로그램이 생겼다'는 단서다. 발견까지만 하고
    모집 여부·마감은 사람이 확인하게 넘긴다(대학게시판과 같은 취급).
    """
    out = []
    for name, prefix, api_url, exclude in NEWSROOMS:
        seen = set()
        for q in NEWS_QUERIES:
            url = (f"{api_url}?search={urllib.parse.quote(q)}&per_page=8"
                   f"&categories_exclude={exclude}&_fields=id,date,link,title")
            try:
                posts = json.loads(fetch(url))
            except Exception as e:
                print(f"[{name}] '{q}' 조회 실패: {type(e).__name__} {e}", file=sys.stderr)
                if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                    break  # 차단이면 키워드를 바꿔도 같다 — 나머지 검색어 요청을 아낀다
                continue
            for p in posts:
                pid = str(p.get("id", ""))
                if pid in seen:
                    continue
                title = strip_tags(p.get("title", {}).get("rendered", ""))
                posted = str(p.get("date", ""))[:10]
                age = _age_days(posted)
                if age is None or age > NEWS_MAX_AGE:
                    continue
                if not any(k in title for k in NEWS_KEYWORDS):
                    continue
                seen.add(pid)
                out.append({
                    "target": "edu",
                    "marker": f"{prefix}:{pid}",
                    "title": f"{title[:70]} ({name})",
                    "core_title": title,
                    "deadline": "",  # 기사에는 마감이 없다
                    "status": "신청중",
                    "link": p.get("link", ""),
                    "note": f"{name} · 보도 {posted} · ⚠️기사(모집 공고 아님) — 프로그램 공식 페이지에서 모집 여부 확인 · {_expire(posted, 90)}",
                })
            time.sleep(0.3)  # 같은 호스트 연속 호출 완화
    return out


# ---------- SK하이닉스 반도체 커리큘럼 공식 사이트 ----------
# 노션 페이지를 Oopy로 호스팅한 사이트라 목록 API도 게시판도 없다. 다만 본문 텍스트는
# 정적으로 내려와, '연도·기수 + 모집/마감' 줄을 회차 단위로 감시하면 새 기수를 잡을 수 있다.
# ※ apex 도메인(skcurriculum.com)은 DNS가 안 떠서 www가 필수다(2026-09-02 확인).
SKC_URL = "https://www.skcurriculum.com/"
SKC_NAME = "SK하이닉스 반도체 커리큘럼"
SKC_ROUND = re.compile(r"20\d\d|\d+\s*기")
SKC_ACTION = ("모집", "마감", "지원", "신청", "접수", "선발", "설명회", "안내", "특전")


def from_skcurriculum(today):
    try:
        raw = fetch(SKC_URL)
    except Exception as e:
        print(f"[{SKC_NAME}] 접속 실패: {type(e).__name__} {e}", file=sys.stderr)
        return []
    body = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    lines, seen = [], set()
    for chunk in html.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n"):
        line = " ".join(chunk.split())
        if not (4 < len(line) < 90) or line in seen:
            continue
        seen.add(line)
        # 회차(연도·기수)와 모집 동사가 함께 있는 줄만 '회차 소식'으로 본다.
        if SKC_ROUND.search(line) and any(a in line for a in SKC_ACTION):
            lines.append(line)
    out = []
    for line in lines:
        key = norm(line)[:40]
        date = re.search(r"20\d\d[-.]\d\d[-.]\d\d", line)
        out.append({
            "target": "edu",
            "marker": f"SKCURR:{key}",
            "title": f"{line[:70]} ({SKC_NAME})",
            "core_title": line,
            "deadline": date.group(0).replace(".", "-") if date else "",
            "status": "신청중",
            "link": SKC_URL,
            "note": f"{SKC_NAME} 공식 사이트 · ⚠️마감·자격은 사이트에서 직접 확인 · {_expire(today, 120)}",
        })
    return out


# ---------- 정부 보도자료 (산업통상부) ----------
# 계약학과 신설·특성화대학 선정·인력양성 사업은 기관 공고보다 부처 보도자료가 먼저다.
# 목록은 상세 링크가 javascript:article.view('seq')라 seq만 뽑아 view URL을 조립한다.
# ※ 과기정통부(msit.go.kr)는 2026-09-02 확인 시점에 시스템 점검 중이라 미추가.
# motie.go.kr은 motir.go.kr로 301 리다이렉트된다. 옛 도메인을 쓰면 러너에서
# 리다이렉트 구간이 타임아웃으로 죽어 소스가 통째로 날아간다(2026-09-02 실측). 정본을 직접 쓴다.
MOTIE_LIST = "https://www.motir.go.kr/kor/article/ATCL3f49a5a8c?pageIndex={}"
MOTIE_PAGES = 2  # 1페이지 10건. 보도자료는 하루 5~10건이라 2페이지면 연휴 뒤에도 덮인다
MOTIE_VIEW = "https://www.motir.go.kr/kor/article/ATCL3f49a5a8c/{}/view"
MOTIE_NAME = "산업통상부 보도자료"
# 보도자료 전체를 담으면 노션이 산업 뉴스로 덮인다. 주제와 교육 키워드가 '둘 다' 있어야 한다.
MOTIE_TOPIC = ("반도체", "소부장", "시스템반도체")
MOTIE_EDU = ("인력", "인재", "양성", "교육", "아카데미", "계약학과", "특성화", "부트캠프", "훈련", "장학")


def from_motie(today):
    raw = ""
    for pg in range(1, MOTIE_PAGES + 1):
        try:
            raw += fetch(MOTIE_LIST.format(pg))
        except Exception as e:
            print(f"[{MOTIE_NAME}] {pg}페이지 접속 실패: {type(e).__name__} {e}", file=sys.stderr)
    if not raw:
        return []
    out, seen = [], set()
    for m in re.finditer(r"article\.view\('(\d+)'\)[^>]*>(.*?)</a>", raw, re.S):
        seq, title = m.group(1), strip_tags(m.group(2))
        if not title or len(title) < 6:
            continue
        if not (any(k in title for k in MOTIE_TOPIC) and any(k in title for k in MOTIE_EDU)):
            continue
        if seq in seen:  # 페이지 경계에서 같은 글이 두 번 잡힐 수 있다
            continue
        seen.add(seq)
        out.append({
            "target": "edu",
            "marker": f"MOTIE:{seq}",
            "title": f"{title[:70]} ({MOTIE_NAME})",
            "core_title": title,
            "deadline": "",
            "status": "신청중",
            "link": MOTIE_VIEW.format(seq),
            "note": f"{MOTIE_NAME} · ⚠️정책 발표(모집 공고 아님) — 주관기관·모집일정 별도 확인 · {_expire(today, 90)}",
        })
    return out


# ---------- 대학 반도체 관련 학과 게시판 (성균관대) ----------
# 계약학과·채용연계 과정 모집은 학과 게시판에 뜨는데 CMS가 학교마다 다르다.
# 성균관대는 두 곳이 서로 다른 엔진이라 각각 파서를 둔다(둘 다 2026-09-02 실측).
#   반도체시스템공학과: 자체 oxbbs, BID가 글번호, 페이지 인코딩이 EUC-KR
#   전자전기공학부 취업공지: notice_job.do, articleNo가 글번호, dl 블록 구조
SKKU_SEMICON = "https://semicon.skku.edu/index.php?mt=page&mp=4_1&mm=oxbbs&oxid=1"
SKKU_SEMICON_BASE = "https://semicon.skku.edu/"
SKKU_ICE = "https://ice.skku.edu/ice/notice_job.do"
SKKU_ICE_BASE = "https://ice.skku.edu/ice/notice_job.do"
# 취업 게시판은 일반 채용공고가 대부분이라 교육성 키워드가 있어야 등록한다.
# 학과 게시판은 재학생 학사 공지가 본업이라 '교육'·'과정' 같은 낱말만으로는
# 사사표기 안내·의무이수제까지 다 걸린다. 두 겹으로 거른다.
#   (1) 프로그램 고유명사가 있으면 통과 — 이름만으로 모집 성격이 분명하다
PROGRAM_NOUNS = ("계약학과", "부트캠프", "아카데미", "커리큘럼", "채용연계", "채용 연계",
                 "인턴십", "교육과정", "채용조건형")
#   (2) 아니면 '모집 행위 + 교육성 낱말'이 함께 있어야 한다
RECRUIT_WORDS = ("모집", "선발", "수강생", "참가자", "지원자", "개설")
PROGRAM_KEYWORDS = ("교육", "양성", "실습", "과정", "트랙", "스쿨", "캠프", "특성화", "장학")
# 재학생 학사 행정·학부생이 지원할 수 없는 글은 위를 통과해도 뺀다
# ('박사장학생 선발'이 '장학'으로, '사사표기 안내'가 '특성화'로 걸려 들어왔다).
PROGRAM_EXCLUDE = ("박사", "경력직", "석박사통합", "교원", "전임교원", "연구원 채용", "포닥",
                   "사사표기", "의무 이수", "이수제", "자격조건", "수혜", "등록금", "휴학",
                   "복학", "졸업요건", "수강신청", "학점 인정", "성적")


def is_program_notice(title):
    """게시판 글 제목이 '지원할 수 있는 프로그램 모집'으로 보이는지."""
    if any(k in title for k in PROGRAM_EXCLUDE):
        return False
    if any(k in title for k in PROGRAM_NOUNS):
        return True
    return any(k in title for k in RECRUIT_WORDS) and any(k in title for k in PROGRAM_KEYWORDS)


def from_skku(today):
    out = []

    # 반도체시스템공학과 공지 (EUC-KR)
    try:
        raw = fetch(SKKU_SEMICON, encoding="euc-kr")
        for m in re.finditer(r'href="([^"]*BID=(\d+)[^"]*cmd=view)"[^>]*>(.*?)</a>', raw, re.S):
            href, bid, title = m.group(1), m.group(2), strip_tags(m.group(3))
            if not title or len(title) < 5:
                continue
            if not is_program_notice(title):
                continue
            out.append({
                "target": "edu",
                "marker": f"SKKUSEM:{bid}",
                "title": f"{title[:70]} (성균관대 반도체시스템공학과)",
                "core_title": title,
                "deadline": "",
                "status": "신청중",
                "link": SKKU_SEMICON_BASE + html.unescape(href),
                "note": f"성균관대 반도체시스템공학과 공지 · ⚠️마감·자격은 게시글 직접 확인 · {_expire(today, 90)}",
            })
    except Exception as e:
        print(f"[성균관대 반도체시스템] 실패: {type(e).__name__} {e}", file=sys.stderr)

    # 전자전기공학부 취업공지 (dl 블록마다 글번호 + 제목 + 게시일)
    try:
        raw = fetch(SKKU_ICE)
        for blk in re.split(r'(?=<dl class="board-thumb-content-wrap)', raw)[1:]:
            a = re.search(r"articleNo=(\d+)", blk)
            d = re.search(r"<dt[^>]*>(.*?)</dt>", blk, re.S)
            if not (a and d):
                continue
            title = re.sub(r"\s*(NEW|새글)\s*$", "", strip_tags(d.group(1)))
            if not is_program_notice(title):
                continue
            posted = re.search(r"20\d\d[-.]\d\d[-.]\d\d", blk)
            posted = posted.group(0).replace(".", "-") if posted else today
            if (_age_days(posted) or 0) > 120:  # 지난 회차는 버린다
                continue
            out.append({
                "target": "edu",
                "marker": f"SKKUICE:{a.group(1)}",
                "title": f"{title[:70]} (성균관대 전자전기 취업공지)",
                "core_title": title,
                "deadline": "",
                "status": "신청중",
                "link": f"{SKKU_ICE_BASE}?mode=view&articleNo={a.group(1)}",
                "note": f"성균관대 전자전기 취업공지 · 게시 {posted} · ⚠️마감·자격은 게시글 직접 확인 · {_expire(posted, 90)}",
            })
    except Exception as e:
        print(f"[성균관대 전자전기] 실패: {type(e).__name__} {e}", file=sys.stderr)

    return out


# ---------- 범위 확장 (2026-12-02) ----------
# 2026 겨울 탐색에서 SPTA(유료 클린룸 실습)와 SEMI Chip the Future를 사용자가 먼저 찾아왔다.
# 둘 다 이 수집기의 소스 목록 밖이었다. 민간 실습기관·국제 학생대회·연구인턴십 갈래를 추가한다.

def _rss_items(raw):
    """RSS <item>들을 (제목, 링크, 게시일 YYYY-MM-DD, 본문텍스트)로."""
    from email.utils import parsedate_to_datetime
    out = []
    for item in re.findall(r"<item>(.*?)</item>", raw, re.S):
        def tag(name):
            m = re.search(rf"<{name}>(.*?)</{name}>", item, re.S)
            return re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1)) if m else ""
        try:
            pub = parsedate_to_datetime(tag("pubDate")).astimezone(KST).strftime("%Y-%m-%d")
        except Exception:
            pub = ""
        body = tag("content:encoded") or tag("description")
        out.append((strip_tags(tag("title")), tag("link").strip(), pub, strip_tags(html.unescape(body))))
    return out


SPTA_FEED = "https://www.sptakorea.com/blog-feed.xml"
SPTA_KW = ("교육신청", "예약", "모집", "교육비", "교육 과정")
SPTA_OPEN_RE = re.compile(r"(\d{1,2})월\s*(\d{1,2})일\s*\([^)]{1,3}\)\s*(오전|오후)\s*(\d{1,2})시")


def from_spta(today):
    """SPTA 반도체공정기술교육원(수원 광교) — 유료 클린룸 공정·소자 제작 실습(재학생 50~95만원).

    매달 '다음 달 교육 예약 오픈' 공지가 올라오고 선착순이라 오픈 일시가 사실상 마감이다.
    본문에서 '12월 2일(수) 오전 10시' 꼴의 오픈 시각을 뽑아 제목 앞에 붙인다.
    예약 5영업일 전 취소는 전액 환불(spta-refund 페이지, 2026-12-02 확인).
    """
    out = []
    for title, link, pub, body in _rss_items(fetch(SPTA_FEED)):
        if not any(k in title for k in SPTA_KW):
            continue
        age = _age_days(pub) if pub else None
        if age is not None and age > 45:
            continue
        m = SPTA_OPEN_RE.search(body)
        opening = ""
        if m:
            mon, day, ampm, hr = int(m.group(1)), int(m.group(2)), m.group(3), int(m.group(4))
            year = int(pub[:4]) if pub else datetime.now(KST).year
            if pub and mon < int(pub[5:7]):
                year += 1  # 12월 게시글의 '1월 N일'
            opening = f"{year}-{mon:02d}-{day:02d} {ampm} {hr}시"
            if (_age_days(opening) or 0) > 14:
                continue  # 지난 달 회차 예약 공지 — 자리는 이미 찼다
        out.append({
            "target": "edu",
            "marker": f"SPTA:{link.rsplit('/', 1)[-1][:60]}",
            "title": f"{'[예약오픈 ' + opening + '] ' if opening else ''}{title} (SPTA 반도체공정기술교육원)",
            "core_title": title,
            "deadline": "",  # 선착순 — 오픈 시각이 사실상 마감
            "status": "신청중",
            "link": link or "https://www.sptakorea.com/",
            "note": (f"유료 클린룸 실습(수원) · 게시 {pub or '?'} · "
                     f"{'예약 오픈 ' + opening + ' 선착순 · ' if opening else ''}"
                     f"교육 5영업일 전 취소 전액환불 · 마감 공석은 매일 09시 재오픈 {_expire(pub, 45)}"),
        })
    return out


SEMI_CTF = "https://semifoundation.org/chip-the-future-challenge/"
SEMI_CTF_FORM = "https://semifoundation.org/chip-the-future-challenge-team-registration-form/"
_MONTHS = {m: i for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"), 1)}


def _en_date(s):
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),\s*(20\d\d)", s)
    if not m or m.group(1).lower() not in _MONTHS:
        return ""
    return f"{m.group(3)}-{_MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"


def from_semi_ctf(today):
    """SEMI Foundation Chip the Future Challenge — 학부 2~5인 팀(같은 학교), 한국 권역 별도.

    공식 페이지의 'Competition Timeline'에서 등록 오픈·초록 마감을 읽는다.
    초록 마감 전이면 공모전으로 올리고, 지났으면 다음 회차 공지가 뜰 때까지 조용히 둔다.
    (제출 양식은 마감 뒤에도 열려 있었다 — 양식이 열려 있다고 접수 중인 게 아니다.)
    """
    text = strip_tags(fetch(SEMI_CTF))
    opens = _en_date(text.split("Registration Opens", 1)[1][:60]) if "Registration Opens" in text else ""
    due = _en_date(text.split("Abstract Submission Deadline", 1)[1][:60]) if "Abstract Submission Deadline" in text else ""
    final = _en_date(text.split("Final Challenge Submission Deadline", 1)[1][:60]) if "Final Challenge Submission" in text else ""
    if not due or due < today:
        return []
    season = due[:4]
    return [{
        "target": "contest",
        "marker": f"SEMICTF:{season}",
        "title": f"SEMI Foundation Chip the Future Challenge {season} (학부 Innovation 트랙)",
        "core_title": f"Chip the Future Challenge {season}",
        "deadline": due,
        "status": "예정" if opens and opens > today else "접수중",
        "link": SEMI_CTF,
        "note": (f"SEMI Foundation · 대상 같은 학교 학부생 2~5인 팀, 한국 권역 별도 · "
                 f"등록 {opens or '?'} · 영어 초록 400단어 마감 {due} · 본선 최종제출 {final or '?'} · "
                 f"글로벌 1위 USD 5,000 · 제출 {SEMI_CTF_FORM}"),
    }]


MIMORY = "https://micron-mimoryawards.org.tw/"


def from_mimory(today):
    """마이크론 MIMORY Awards(대만 칭화대 주관, 아시아 학부생 이상) — 공정·소재·소자·제조 4개 부문.

    중국어 페이지의 '即日起至YYYY/M/D' = 온라인 등록 마감, 그 뒤 'YYYY/M/D … 23:59' = 기획서 마감.
    팀 최대 5명(하한 없음)·타교 혼합 허용, 기획서·발표는 영어, 결선은 대만 현장(해외팀 1인 USD600 보조).
    """
    text = strip_tags(fetch(MIMORY))
    reg = re.search(r"即日起至\s*(20\d\d)/(\d{1,2})/(\d{1,2})", text)
    if not reg:
        return []
    due = f"{reg.group(1)}-{int(reg.group(2)):02d}-{int(reg.group(3)):02d}"
    if due < today:
        return []
    prop = re.search(r"至\s*(20\d\d)/(\d{1,2})/(\d{1,2})\s*\([^)]*\)\s*23:59", text[reg.end():])
    prop_s = f"{prop.group(1)}-{int(prop.group(2)):02d}-{int(prop.group(3)):02d}" if prop else "?"
    return [{
        "target": "contest",
        "marker": f"MIMORY:{due[:4]}",
        "title": f"Micron MIMORY Awards {due[:4]} (미국 마이크론·대만 칭화대 반도체 학생대회)",
        "core_title": f"Micron MIMORY Awards {due[:4]}",
        "deadline": due,
        "status": "접수중",
        "link": MIMORY,
        "note": (f"대상 아시아 대학 학부 1학년 이상 · 팀 ≤5명(타교 혼합 가능, 지도교수 선택) · "
                 f"등록 ~{due} · 영어 기획서 ~{prop_s}(수업 보고서도 가능) · 결선 대만 현장 · "
                 f"부문: 선진공정/신소재/소자설계/생산제조"),
    }]


POSTECH_SEMI = "https://gradsemi.postech.ac.kr/community/notices/"
POSTECH_KW = ("학부", "연구참여", "인턴", "캠프", "체험", "방학", "실습", "교육생")


def from_postech_semi(today):
    """POSTECH 반도체대학원 공지 — 타교 학부 3·4학년 대상 방학 연구참여(생활비 지원)가 여기 뜬다.
    2026 겨울 회차(~11/16)를 놓쳤다. 목록엔 마감일이 없어 제목의 '(~MM.DD.)'만 읽는다."""
    raw = fetch(POSTECH_SEMI)
    out = []
    for link, inner in re.findall(
            r"<a href='(https://gradsemi\.postech\.ac\.kr/notice/[^']+)'[^>]*PressListItem-link'>(.*?)</a>", raw, re.S):
        t = re.search(r"PressListItem-title'>(.*?)</div>", inner, re.S)
        title = strip_tags(re.sub(r"<span class='PressListItem-notice'>.*?</span>", "", t.group(1) if t else inner))
        if not any(k in title for k in POSTECH_KW):
            continue
        link = link.split("/?")[0]
        dl = ""
        # '(~11.16.)' 또는 연도가 붙은 '(~26.4.30)'
        m = re.search(r"~\s*(?:(\d{2})\.\s*)?(\d{1,2})\.\s*(\d{1,2})", title)
        if m and 1 <= int(m.group(2)) <= 12:
            if m.group(1):
                y = 2000 + int(m.group(1))
            else:
                y = int(today[:4]) + (1 if int(m.group(2)) < int(today[5:7]) - 6 else 0)
            dl = f"{y}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            if dl < today:
                continue
        out.append({
            "target": "edu",
            "marker": f"POSTECHSEMI:{urllib.parse.unquote(link).rstrip('/').rsplit('/', 1)[-1][:60]}",
            "title": f"{title[:70]} (POSTECH 반도체대학원)",
            "core_title": title,
            "deadline": dl,
            "status": "신청중",
            "link": link,
            "note": f"POSTECH 반도체대학원 공지 · 타교 학부생 대상 여부·학년은 본문 확인 {_expire(today, 60)}",
        })
    return out


UST_INTERN = "https://kist.re.kr/kist_school_ko/index.do"


def from_ust_intern(today):
    """UST 연구인턴십(32개 출연연, 학부 4학기 이상, 5주 120만원) — 하계·동계 연 2회.
    KIST스쿨 메인 공지에 선발공고가 뜬다. 본문의 '지원기간: M.D.(요일) HH:MM∼M.D.' 로 마감을 읽는다."""
    raw = fetch(UST_INTERN)
    out = []
    for href, title, date, summ in re.findall(
            r'href="(/kist_school_ko/aboutusNoticeList\.do\?mode=view&articleNo=\d+[^"]*)"[^>]*>\s*'
            r'<div class="main-notice__title">(.*?)</div>\s*<div class="main-notice__date">(.*?)</div>\s*'
            r'<div class="main-notice__summary">(.*?)</div>', raw, re.S):
        title, summ = strip_tags(title), strip_tags(summ)
        if "인턴" not in title:
            continue
        date = strip_tags(date)
        m = re.search(r"지원기간\s*:?\s*\d{1,2}\.\s*\d{1,2}\.[^∼~]*[∼~]\s*(\d{1,2})\.\s*(\d{1,2})\.", summ)
        dl = ""
        if m:
            y = int(date[:4]) + (1 if int(m.group(1)) < int(date[5:7]) else 0)
            dl = f"{y}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
            if dl < today:
                continue
        elif (_age_days(date) or 0) > 30:
            continue
        art = re.search(r"articleNo=(\d+)", href).group(1)
        out.append({
            "target": "edu",
            "marker": f"UST:{art}",
            "title": f"{title[:70]} (UST 연구인턴십)",
            "core_title": title,
            "deadline": dl,
            "status": "신청중",
            "link": "https://kist.re.kr" + html.unescape(href),
            "note": f"출연연 연구인턴 · 학부 4학기 이상 · 지원 intern.ust.ac.kr · 게시 {date}",
        })
    return out


# ---------- 노션 ----------

# 같은 대회가 위비티·링커리어·캠퍼스픽·교내 게시판에 제각각 다른 제목으로 올라온다.
# 괄호·연도·회차·'안내/모집' 같은 꾸밈을 떼고 비교한다.
CONTEST_NOISE_RE = re.compile(
    r"\[.*?\]|【.*?】|\(.*?\)|「|」|<|>|‘|’|'|\"|SPECIAL|신규|"
    r"20\d\d|제\s*\d+\s*회|\d+기|참가자?\s*모집|공모요강|(?:시행|개최)?\s*안내|대회$", re.I)


def contest_key(title):
    # 같은 대회를 학교·사이트마다 다르게 적는다: '장애·非장애' vs '장애-비장애', '2027년 … 참여학생 모집 홍보'
    t = title.replace("非", "비")
    t = re.sub(r"\d{2,4}\s*년|참여\s*학생|참가자|모집|홍보|안내", " ", t)
    return norm(CONTEST_NOISE_RE.sub(" ", t))


def dedup_contests(items):
    """공모전끼리 같은 대회를 하나로 합친다. 마감일·참가판정이 있는 쪽을 남기고,
    버린 쪽 출처는 메모에 '다른 출처'로 붙인다(교내 게시판 글이면 학교도 홍보 중이라는 뜻)."""
    import difflib
    rank = {"가능": 0, "확인필요": 1, "대상아님": 2}
    kept = []
    for it in items:
        if it["target"] != "contest":
            kept.append(it)
            continue
        k = contest_key(it["title"])
        dup = None
        for kt in kept:
            if kt["target"] != "contest":
                continue
            k2 = contest_key(kt["title"])
            short = min(len(k), len(k2))
            if short >= 6 and (k in k2 or k2 in k or difflib.SequenceMatcher(None, k, k2).ratio() >= 0.8):
                dup = kt
                break
        if not dup:
            kept.append(it)
            continue
        better = (bool(it["deadline"]), -rank.get(it.get("eligibility"), 1)) > \
                 (bool(dup["deadline"]), -rank.get(dup.get("eligibility"), 1))
        win, lose = (it, dup) if better else (dup, it)
        win["note"] += f" · 다른 출처: {lose['note'].split(' · ')[0]} {lose['link']}"
        if lose.get("origin") == "교내":
            win["origin"] = "교내"  # 학교 게시판에도 올라온 대회 — 교내 필터에서 보이게
        if win is not dup:
            kept[kept.index(dup)] = win
    return kept


def dedup_scholars(items):
    """같은 장학이 교내 [홍보] 글·드림스폰·한국장학재단에 겹쳐 온다. 교내 글(추천 절차가 학교에 있음) >
    드림스폰(공고 바로가기·자격 구조화) > 한국장학재단 순으로 하나만 남기고 메모에 다른 출처를 적는다."""
    import difflib
    rank = lambda i: 0 if i["marker"].startswith("DGU") else 1 if i["marker"].startswith("DS:") else 2
    def key(t):
        t = re.sub(r"\(.*?\)|\[.*?\]|（.*?）|20\d\d\s*년?도?|제?\s*\d+\s*기|\d학기|재단법인|\(재\)|사단법인|"
                   r"장학생|장학금|장학|선발|모집|신청|안내|예상|일반|신규|드림스폰\s*강력추천", "", t)
        return norm(t)
    kept = []
    for it in sorted((i for i in items if i["target"] == "scholar"), key=rank):
        k = key(it["title"])
        dup = next((d for d in kept if len(k) >= 4 and (k in key(d["title"]) or key(d["title"]) in k
                    or difflib.SequenceMatcher(None, k, key(d["title"])).ratio() >= 0.8)), None)
        if dup:
            dup["note"] += f" · 다른 출처: {it['note'].split(' · ')[0]}"
            if not dup["deadline"] and it["deadline"] and it["status"] != "예정":
                dup["deadline"] = it["deadline"]
            continue
        kept.append(it)
    return [i for i in items if i["target"] != "scholar"] + kept


def refresh_scholars(items):
    """이미 등록된 장학 행을 이번 판정으로 고친다 — 판정 규칙을 고쳐도 기존 행엔 반영이 안 되던 문제.

    같은 마커(SRC)인 행만, 바뀐 칸(해당여부·구분·신청마감·자격조건·금액)만 고친다.
    사람이 '✅ 신청완료'로 바꾼 행과 사람이 고친 마감(이번 판정이 빈 값)은 건드리지 않는다."""
    by_marker = {i["marker"]: i for i in items if i["target"] == "scholar"}
    changed, cursor = [], None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        res = notion(f"/databases/{SCHOLAR_DB}/query", method="POST", data=payload)
        for page in res["results"]:
            p = page["properties"]
            note = "".join(t["plain_text"] for t in p["주요 일정"]["rich_text"])
            mk = re.search(r"\[SRC:([^\]]+)\]", note)
            it = by_marker.get(mk.group(1)) if mk else None
            if not it or ((p["상태"]["select"] or {}).get("name") == "✅ 신청완료"):
                continue
            upd, what = {}, []
            if (p["해당여부"]["select"] or {}).get("name") != it["eligibility"]:
                upd["해당여부"] = {"select": {"name": it["eligibility"]}}
                what.append(f"해당여부→{it['eligibility']}")
            if (p["구분"]["select"] or {}).get("name") != it["kind"]:
                upd["구분"] = {"select": {"name": it["kind"]}}
            cur_dl = (p["신청마감"]["date"] or {}).get("start", "")
            if it["deadline"] and not cur_dl:
                upd["신청마감"] = {"date": {"start": it["deadline"]}}
                what.append(f"마감→{it['deadline']}")
            if upd:
                upd["자격조건"] = {"rich_text": [{"text": {"content": it["qualify"][:2000]}}]}
                if it["amount"]:
                    upd["금액"] = {"rich_text": [{"text": {"content": it["amount"]}}]}
                if not DRY:
                    notion(f"/pages/{page['id']}", method="PATCH", data={"properties": upd})
                title = "".join(t["plain_text"] for t in p["장학명"]["title"])
                changed.append((title, ", ".join(what) or "구분·자격 문구"))
        if not res.get("has_more"):
            return changed
        cursor = res["next_cursor"]


def norm(s):
    """제목 비교용 정규화 — 공백·괄호·기호 제거, 소문자."""
    return re.sub(r"[\s()\[\]<>·,.\-–—/'\"“”]+", "", s).lower()


RAW_TITLES = {}  # DB별 원래 제목 — 인턴은 출처마다 기관명 표기가 달라 정규화 제목만으로 못 잡는다


def existing_rows(db_id, title_prop, note_prop="주요 일정"):
    """DB의 기등록 마커 집합과 정규화 제목 목록.

    마커는 이 스크립트가 심은 것만 있으므로, 그 이전에 사람이/클로드가 넣은 행은
    제목으로만 식별할 수 있다. 둘 다 써서 중복을 막는다.
    (공유용 DB는 마커를 '안내' 열에 심으므로 note_prop로 열 이름을 받는다.)
    """
    markers, titles = set(), []
    RAW_TITLES[db_id] = raw = []
    cursor = None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        res = notion(f"/databases/{db_id}/query", method="POST", data=payload)
        for page in res["results"]:
            props = page["properties"]
            note = "".join(
                t["plain_text"] for t in props.get(note_prop, {}).get("rich_text", [])
            )
            markers.update(re.findall(r"\[SRC:([^\]]+)\]", note))
            # 초기 도입기 마커 형식([ISRC:2514])도 인식
            markers.update(f"ISRC:{m}" for m in re.findall(r"\[ISRC:(\d+)\]", note))
            title = "".join(t["plain_text"] for t in props.get(title_prop, {}).get("title", []))
            if title:
                titles.append(norm(title))
                raw.append(title)
        if not res.get("has_more"):
            return markers, titles
        cursor = res["next_cursor"]


def class_periods(note):
    """메모 문자열에서 '실제로 그 자리에 있어야 하는' 날짜 구간만 뽑는다.

    같은 메모에 신청기간과 교육기간이 섞여 있어(신청 08-04~08-13 · 교육 08-18~08-19)
    날짜쌍을 통째로 긁으면 신청창까지 일정으로 오해한다. '·'로 끊어서
    신청·모집·접수가 붙은 조각은 버린다. ISRC처럼 이론/실습이 나뉜 행은 둘 다 잡힌다.
    """
    out = []
    for seg in note.split("·"):
        if any(k in seg for k in ("신청", "모집", "접수")):
            continue
        out.extend(re.findall(r"(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})", seg))
    return out


def booked_periods():
    """'✅ 신청완료' 행이 잡아먹은 날짜 구간 — [(교육명, 시작, 끝), ...]."""
    out, cursor = [], None
    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor
        res = notion(f"/databases/{EDU_DB}/query", method="POST", data=payload)
        for page in res["results"]:
            props = page["properties"]
            if (props.get("상태", {}).get("select") or {}).get("name") != "✅ 신청완료":
                continue
            title = "".join(t["plain_text"] for t in props.get("교육명", {}).get("title", []))
            note = "".join(t["plain_text"] for t in props.get("주요 일정", {}).get("rich_text", []))
            out.extend((title, s, e) for s, e in class_periods(note))
        if not res.get("has_more"):
            return out
        cursor = res["next_cursor"]


def conflicts(item, booked):
    """이미 신청한 교육과 날짜가 겹치는지. 겹치면 경고 문구를 만든다."""
    hits = []
    for s, e in class_periods(item["note"]):
        for title, bs, be in booked:
            if s <= be and bs <= e:  # 구간 교집합
                hits.append(f"{title}({bs[5:]}~{be[5:]})")
    # 이론/실습처럼 한 강좌가 여러 구간이면 같은 이름이 겹쳐 잡힌다
    hits = list(dict.fromkeys(hits))
    return f"⚠️충돌: {', '.join(hits)}" if hits else ""


def is_known(item, markers, titles):
    if item["marker"] in markers:
        return True
    if item["target"] == "intern" and any(
            opportunities.same_posting(item["title"], t) for t in RAW_TITLES.get(INTERN_DB, [])):
        return True
    # 마커 없이 이미 등록된 행 방어 — 제목이 서로 포함 관계면 같은 강좌로 본다.
    core = norm(item["core_title"])
    if len(core) < 6:  # 너무 짧은 제목은 오탐 위험이 커 마커만 믿는다
        return False
    if any(core in t or t in core for t in titles):
        return True
    if item["target"] == "contest":  # 공모전은 사이트마다 제목 꾸밈이 달라 한 번 더 본다
        import difflib
        k = contest_key(item["title"])
        for t in titles:
            k2 = contest_key(t)
            if min(len(k), len(k2)) >= 6 and (k in k2 or k2 in k or difflib.SequenceMatcher(None, k, k2).ratio() >= 0.8):
                return True
    return False


def classify(title):
    """교육·강의 DB의 '분야' select 값 추론. 확신 없으면 '공통'."""
    t = title.lower()
    # '소자'는 '수동소자'(RF·아날로그)까지 걸려 오분류를 내므로 넣지 않는다.
    process = ("공정", "증착", "식각", "포토", "박막", "tcad", "패키징", "package", "웨이퍼")
    digital = ("verilog", "rtl", "soc", "asic", "fpga", "디지털", "hls", "layout", "logic", "innovus", "place and route")
    analog = ("pll", "rf", "pmic", "dc-dc", "아날로그", "컨버터", "수동소자", "wireless", "트랜스시버", "mixed", "전력반도체")
    if any(k in t for k in process):
        return "공정"
    if any(k in t for k in analog):
        return "아날로그설계"
    if any(k in t for k in digital):
        return "디지털설계"
    return "공통"


def contest_type(title):
    """공모전 DB의 '방식' select 값 추론."""
    t = title.lower()
    if any(k in t for k in ("ai", "데이터", "머신러닝", "딥러닝")):
        return "AI·데이터"
    if any(k in t for k in ("설계", "회로", "칩", "verilog", "rtl")):
        return "설계"
    return "복합"


def to_iso(s):
    """'2026-07-20 09:00' → ISO8601(KST), '2026-07-20' → 날짜만. 실패 시 None.

    시각을 모르는데 자정 datetime으로 넣으면 노션이 '9월 18일 오전 12:00'으로 보여줘
    마감이 그날 0시인 것처럼 읽힌다. 날짜만 있으면 날짜 속성으로 둔다.
    """
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=KST).isoformat()
    except ValueError:
        pass
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def add_row(item):
    # 유형(기업/계약학과/부트캠프/정부)은 기존 '분야'(공정/설계)와 다른 축이라
    # select를 새로 만들지 않고 메모 앞머리에 붙인다 — DB 스키마를 건드리지 않는다.
    tag = f"[{program_type(item['title'], item['note'])}] " if item["target"] == "edu" else ""
    note = f"{tag}{item['note']} · [SRC:{item['marker']}]"
    if item["target"] == "scholar":
        # 장학은 축이 다르다 — '분야'(공정/설계) 대신 구분·해당여부·금액을 쓴다.
        props = {
            "장학명": {"title": [{"text": {"content": item["title"][:200]}}]},
            "상태": {"select": {"name": item["status"]}},
            "구분": {"select": {"name": item["kind"]}},
            "해당여부": {"select": {"name": item["eligibility"]}},
            "링크": {"url": item["link"]},
            "자격조건": {"rich_text": [{"text": {"content": item["qualify"][:2000]}}]},
            "주요 일정": {"rich_text": [{"text": {"content": note[:2000]}}]},
        }
        if item["amount"]:
            props["금액"] = {"rich_text": [{"text": {"content": item["amount"]}}]}
        iso = to_iso(item["deadline"]) if item["deadline"] else None
        if iso:
            props["신청마감"] = {"date": {"start": iso}}
        notion("/pages", method="POST",
               data={"parent": {"database_id": SCHOLAR_DB}, "properties": props})
        return
    if item["target"] == "intern":
        props = {
            "공고명": {"title": [{"text": {"content": item["title"][:200]}}]},
            "상태": {"select": {"name": item["status"]}},
            "유형": {"select": {"name": item.get("kind") or "기타"}},
            "해당여부": {"select": {"name": item["eligibility"]}},
            "기관": {"rich_text": [{"text": {"content": (item.get("org") or "")[:200]}}]},
            "링크": {"url": item["link"]},
            "자격조건": {"rich_text": [{"text": {"content": item.get("qualify", "")[:2000]}}]},
            "주요 일정": {"rich_text": [{"text": {"content": note[:2000]}}]},
        }
        if item.get("field"):
            props["분야"] = {"select": {"name": item["field"]}}
        iso = to_iso(item["deadline"]) if item["deadline"] else None
        if iso:
            props["신청마감"] = {"date": {"start": iso}}
        notion("/pages", method="POST", data={"parent": {"database_id": INTERN_DB}, "properties": props})
        return
    if item["target"] == "edu":
        db_id = EDU_DB
        props = {
            "교육명": {"title": [{"text": {"content": item["title"][:200]}}]},
            "상태": {"select": {"name": item["status"]}},
            "분야": {"select": {"name": classify(item["title"])}},
            "링크": {"url": item["link"]},
            "주요 일정": {"rich_text": [{"text": {"content": note[:2000]}}]},
        }
        if item.get("eligibility"):
            props["해당여부"] = {"select": {"name": item["eligibility"]}}
        date_prop = "신청마감"
    else:
        db_id = CONTEST_DB
        props = {
            "대회명": {"title": [{"text": {"content": item["title"][:200]}}]},
            "상태": {"select": {"name": item["status"]}},
            "방식": {"select": {"name": contest_type(item["title"])}},
            "링크": {"url": item["link"]},
            "참가": {"select": {"name": item.get("eligibility") or "확인필요"}},
            "출처": {"select": {"name": item.get("origin") or "외부"}},
            "주요 일정": {"rich_text": [{"text": {"content": note[:2000]}}]},
        }
        date_prop = "접수마감"

    iso = to_iso(item["deadline"]) if item["deadline"] else None
    if iso:
        props[date_prop] = {"date": {"start": iso}}

    notion("/pages", method="POST", data={"parent": {"database_id": db_id}, "properties": props})


# 공유용 DB — 개인 신청 상태·개인 메모 없이 순수 교육 정보만. 웹 게시해서 공유한다.
SHARE_DB = "ed571515fdeb4af69f8df0e46b7121a0"


def add_share_row(item):
    """공유용 DB에 교육 정보를 넣는다. 개인 DB와 달리 사람이 손댄 개인 상태가 없어
    그대로 공개해도 안전하다. 마커는 '안내' 열에 심어 중복을 막는다."""
    note = f"[{program_type(item['title'], item['note'])}] {item['note']} · [SRC:{item['marker']}]"
    props = {
        "교육명": {"title": [{"text": {"content": item["title"][:200]}}]},
        "상태": {"select": {"name": item["status"]}},
        "분야": {"select": {"name": classify(item["title"])}},
        "링크": {"url": item["link"]},
        "안내": {"rich_text": [{"text": {"content": note[:2000]}}]},
    }
    iso = to_iso(item["deadline"]) if item["deadline"] else None
    if iso:
        props["신청마감"] = {"date": {"start": iso}}
    notion("/pages", method="POST", data={"parent": {"database_id": SHARE_DB}, "properties": props})


# ---------- 신청완료 교육 → 실행 캘린더 미러 ----------
# 교육 DB에서 '상태'를 손으로 '✅ 신청완료'로 바꾸면, 다음 실행 때 실행 캘린더에
# 교육 일정이 자동 추가된다. 캘린더 '메모'에 [CAL:<키>]를 심어 중복을 막는다.
APPLIED_STATUS = "✅ 신청완료"


def parse_edu_dates(note):
    """'주요 일정' 텍스트에서 교육 기간 (start, end)를 YYYY-MM-DD로 뽑는다. 없으면 (None, None).

    지원 형식:
      · 교육 2026-07-27 09:00 ~ 2026-07-28 18:00   (ISRC/IDEC/KSIA 자동수집)
      · 교육 2026-07-24                              (하루짜리)
      · 교육 7/27(월)~7/29(수)                        (사람이 쓴 자유형식, 올해 연도)
    """
    m = re.search(r"교육\s*(\d{4}-\d{2}-\d{2})[^~]*~\s*(\d{4}-\d{2}-\d{2})", note)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"교육\s*(\d{4}-\d{2}-\d{2})", note)
    if m:
        return m.group(1), m.group(1)
    m = re.search(r"교육\s*(\d{1,2})/(\d{1,2})[^~\d]*(?:~\s*(\d{1,2})/(\d{1,2}))?", note)
    if m:
        y = datetime.now(KST).year
        start = f"{y}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        end = f"{y}-{int(m.group(3)):02d}-{int(m.group(4)):02d}" if m.group(3) else start
        return start, end
    return None, None


def add_calendar_row(title, start, end, key, link, deadline):
    """실행 캘린더에 교육 일정 1건 추가."""
    clean = re.sub(r"^[✅❌]\s*", "", title).strip()
    memo = f"교육 신청완료(자동등록){f' · {link}' if link else ''} · [CAL:{key}]"
    props = {
        "할 일": {"title": [{"text": {"content": f"🎓 {clean[:180]}"}}]},
        "구분": {"select": {"name": "IDEC"}},
        "메모": {"rich_text": [{"text": {"content": memo[:2000]}}]},
    }
    # 교육 날짜가 있으면 그걸, 없으면 신청마감일이라도 넣어 캘린더에서 보이게 한다.
    d_start, d_end = (start, end) if start else (deadline, None)
    if d_start:
        date = {"start": d_start}
        if d_end and d_end != d_start:
            date["end"] = d_end
        props["날짜"] = {"date": date}
        try:
            wd = datetime.strptime(d_start, "%Y-%m-%d").weekday()
            props["요일"] = {"rich_text": [{"text": {"content": WEEKDAY_KR[wd]}}]}
        except ValueError:
            pass
    notion("/pages", method="POST", data={"parent": {"database_id": CALENDAR_DB}, "properties": props})


def mirror_applied_to_calendar():
    """교육 DB에서 상태='✅ 신청완료'인 행을 실행 캘린더에 미러. 추가한 (제목, 시작, 끝) 목록 반환."""
    cal_keys = set()
    for pg in query_all(CALENDAR_DB):
        cal_keys.update(re.findall(r"\[CAL:([^\]]+)\]", prop_text(pg, "메모")))

    added = []
    for pg in query_all(EDU_DB):
        if prop_select(pg, "상태") != APPLIED_STATUS:
            continue
        note = prop_text(pg, "주요 일정")
        m = re.search(r"\[SRC:([^\]]+)\]", note)
        key = m.group(1) if m else f"EDU:{pg['id'][:8]}"
        if key in cal_keys:
            continue
        title = prop_title(pg, "교육명")
        start, end = parse_edu_dates(note)
        link = pg["properties"].get("링크", {}).get("url") or ""
        deadline = (pg["properties"].get("신청마감", {}).get("date") or {}).get("start", "")
        deadline = deadline[:10] if deadline else ""
        if not DRY:
            add_calendar_row(title, start, end, key, link, deadline)
        cal_keys.add(key)
        added.append((title, start, end))
    return added


# ---------- 만료된 미신청 교육 정리 ----------
# 상태가 '✅ 신청완료'가 아닌 교육 중 신청마감 또는 교육이 지난 것을 노션 휴지통으로 보낸다.
# (신청완료는 참여 기록이라 영구 보존, 날짜를 알 수 없는 항목은 판단 불가라 보존.)
def _passed(dstr, today):
    return bool(dstr) and dstr[:10] < today


# 참여·이수 흔적이 있으면(상태 외에 제목/메모로 표시한 경우까지) 만료돼도 보존한다.
KEEP_RE = re.compile(r"✅|수강\s*완료|신청\s*완료|참여\s*완료|이수|수료")


# 마감일이 없는 항목도 너무 오래되면 정리한다.
STALE_DAYS = 60                      # 게시일이 이보다 오래된 발견 항목
POSTED_RE = re.compile(r"(?:게시|보도)\s*(\d{4}[-.]\d{2}[-.]\d{2})")
# '2026 여름계절학기'·'2026년 상반기'처럼 이미 끝난 시즌을 제목에 박은 공지
SEASON_RE = re.compile(r"(20\d\d)\s*(?:년|학년도)?\s*(여름|하계|상반기|1학기)")

# (DB, 제목 속성, 마감 속성, 메모 속성) — 같은 규칙으로 전부 정리한다.
CLEANUP_TARGETS = (
    (EDU_DB, "교육명", "신청마감", "주요 일정"),
    (CONTEST_DB, "대회명", "접수마감", "주요 일정"),
    (SCHOLAR_DB, "장학명", "신청마감", "주요 일정"),
    (INTERN_DB, "공고명", "신청마감", "주요 일정"),
    ("ed571515fdeb4af69f8df0e46b7121a0", "교육명", "신청마감", "안내"),  # 공유 DB
)


def expired_reason(today, title, note, deadline, status, note_keep=True):
    """지난 항목이면 사유, 아니면 ''."""
    _, edu_end = parse_edu_dates(note)
    # 메모의 '이수·수료' 표시는 교육 DB에서만 참여 흔적이다(장학 자격조건의 '이수학기' 등은 아님)
    if status == APPLIED_STATUS or KEEP_RE.search(title) or (note_keep and KEEP_RE.search(note)):
        # 신청·참여한 건 교육이 끝날 때까지는 둔다
        return f"참여 일정 {edu_end} 끝남" if _passed(edu_end, today) else ""
    if _passed(deadline, today):
        return f"마감 {deadline[:10]} 지남"
    if _passed(edu_end, today):
        return f"교육 {edu_end} 지남"
    exp = EXPIRE_RE.search(note)
    if exp and _passed(exp.group(1), today):
        return f"발견 항목 유효기간 {exp.group(1)} 지남"
    if not deadline:
        m = POSTED_RE.search(note)
        if m and (_age_days(m.group(1)) or 0) > STALE_DAYS:
            return f"게시 {m.group(1)} — {STALE_DAYS}일 넘음"
        y = SEASON_RE.search(title)
        # 올해 상반기·여름 공지는 9월부터, 작년 것은 언제나 지난 것
        if y and (int(y.group(1)) < int(today[:4]) or (int(y.group(1)) == int(today[:4]) and today[5:7] >= "09")):
            return f"지난 시즌({y.group(1)} {y.group(2)})"
    return ""


# 정리한 항목의 마커 기록. 노션 휴지통 행은 조회에 안 잡혀서, 출처 게시판에 글이 남아 있으면
# 다음 실행에 '신규'로 다시 등록됐다(2026-12-18 반도체 부트캠프 3월·7월 공지 재등록).
# 워크플로가 실행 뒤 이 파일을 커밋한다. 180일 지난 기록은 버린다.
TOMBSTONE_JSON = os.path.join(os.path.dirname(__file__), "..", "data", "archived_markers.json")
TOMBSTONE_DAYS = 180


def load_tombstones(today):
    try:
        data = json.load(open(TOMBSTONE_JSON, encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cut = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=TOMBSTONE_DAYS)).strftime("%Y-%m-%d")
    return {m: d for m, d in data.items() if d >= cut}


# 이 스크립트가 등록한 마커 — 등록했던 행이 DB에서 사라졌으면 사람이 지운 것이니 다시 넣지 않는다.
# (자동 정리만 묘비를 남기던 때는 손으로 지운 BGF리테일·재게시 공고가 다음 날 그대로 돌아왔다)
REGISTERED_JSON = os.path.join(os.path.dirname(__file__), "..", "data", "registered_markers.json")


def load_registered(today):
    try:
        data = json.load(open(REGISTERED_JSON, encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    cut = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=TOMBSTONE_DAYS)).strftime("%Y-%m-%d")
    return {m: d for m, d in data.items() if d >= cut}


def save_registered(reg):
    if DRY:
        return
    with open(REGISTERED_JSON, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(reg.items())), f, ensure_ascii=False, indent=0)


def save_tombstones(tomb):
    if DRY:
        return
    with open(TOMBSTONE_JSON, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(tomb.items())), f, ensure_ascii=False, indent=0)


def cleanup_expired(today, tomb=None):
    """교육·공모전·장학·공유 DB에서 지난 항목을 휴지통으로. 삭제한 (제목, 사유) 목록 반환.
    tomb(dict)를 주면 지운 행의 [SRC:마커]를 오늘 날짜로 적어 둔다."""
    removed = []
    for db, tprop, dprop, nprop in CLEANUP_TARGETS:
        for pg in query_all(db):
            title = prop_title(pg, tprop)
            note = prop_text(pg, nprop)
            deadline = ((pg["properties"].get(dprop, {}).get("date") or {}).get("start") or "")[:10]
            reason = expired_reason(today, title, note, deadline, prop_select(pg, "상태"), note_keep=(db == EDU_DB))
            if reason:
                if not DRY:
                    notion(f"/pages/{pg['id']}", method="PATCH", data={"archived": True})
                    time.sleep(0.35)  # 한꺼번에 지우면 노션이 429를 낸다
                if tomb is not None:
                    for m in re.findall(r"\[SRC:([^\]]+)\]", note):
                        tomb[m] = today
                removed.append((title, reason))
    return removed


# ---------- 결과 요약 ----------

def render_summary(new, total, errors):
    """액션 실행 요약을 유형별로 묶어 만든다.

    항목마다 [프로그램명 / 주관기관 / 신청대상 / 마감일 / 출처]를 낸다.
    모르는 값은 '확인 필요'로 두고 채워 넣지 않는다 — 요약이 근거처럼 읽히면 안 된다.
    """
    if not new:
        out = [f"## ✅ 신규 없음 (수집 {total}건 전부 기등록)\n"]
        return _with_errors(out, errors)

    out = [f"## 🆕 신규 {len(new)}건 노션 등록\n\n"]
    # 공모전을 교육 유형으로 묶으면 '경진대회=정부 프로그램'이 된다. 축을 나눈다.
    groups = {}
    for i in new:
        if i["target"] == "edu":
            groups.setdefault(program_type(i["title"], i["note"]), []).append(i)
    for label in [t[0] for t in PROGRAM_TYPES] + [DEFAULT_TYPE]:
        rows = groups.get(label)
        if not rows:
            continue
        out.append(f"### {label} ({len(rows)}건)\n\n")
        for i in rows:
            out.append(f"- **{i['title']}**\n")
            out.append(f"  - 주관: {i.get('source', '?')}\n")
            out.append(f"  - 신청대상: {audience(i['note'])}\n")
            out.append(f"  - 마감: {i['deadline'] or '확인 필요'}\n")
            out.append(f"  - 출처: {i['link']}\n")
        out.append("\n")

    for target, label in (("contest", "공모전·경진대회"), ("intern", "인턴·현장실습"), ("scholar", "장학·지원금")):
        rows = [i for i in new if i["target"] == target]
        if not rows:
            continue
        out.append(f"### {label} ({len(rows)}건)\n\n")
        for i in rows:
            out.append(f"- **{i['title']}**\n")
            out.append(f"  - 주관: {i.get('source', '?')}\n")
            if i.get("eligibility"):
                out.append(f"  - 해당: {i['eligibility']}\n")
            out.append(f"  - 마감: {i['deadline'] or '확인 필요'}\n")
            out.append(f"  - 출처: {i['link']}\n")
        out.append("\n")
    return _with_errors(out, errors)


def _with_errors(out, errors):
    if errors:
        out.append("\n### ⚠️ 소스 오류\n")
        out.extend(f"- {e}\n" for e in errors)
    return "".join(out)


# ---------- main ----------

def main():
    today = datetime.now(KST).strftime("%Y-%m-%d")
    items, errors = [], []

    sources = (
        ("ISRC", from_isrc), ("IDEC", from_idec), ("KSIA", from_ksia),
        ("KANC", from_kanc), ("NNFC", from_nnfc), ("wevity", from_wevity),
        ("링커리어", from_linkareer),
        ("대학게시판", from_univ), ("성균관대", from_skku),
        ("기업뉴스룸", from_newsrooms), ("SK커리큘럼", from_skcurriculum),
        ("산업통상부", from_motie),
        ("교내게시판", from_dgu), ("교내공모전", from_dgu_contests), ("캠퍼스픽", from_campuspick), ("씽유", from_thinkyou),
        ("드림스폰", scholarships.from_dreamspon), ("한국장학재단", scholarships.from_kosaf),
        ("SPTA", from_spta), ("SEMI-CTF", from_semi_ctf), ("MIMORY", from_mimory),
        ("POSTECH반도체", from_postech_semi), ("UST인턴", from_ust_intern),
        ("링커리어인턴", lambda t: opportunities.from_linkareer_interns(t, fetch, linkareer_body)),
        ("잡알리오", lambda t: opportunities.from_jobalio(t, fetch, scholarships.text_of)),
        ("링커리어교육", lambda t: opportunities.from_linkareer_edu(t, fetch, linkareer_body)),
    )
    if ONLY:
        want = {n.strip() for n in ONLY.split(",") if n.strip()}
        unknown = want - {n for n, _ in sources}
        if unknown:
            print(f"모르는 소스: {', '.join(sorted(unknown))}", file=sys.stderr)
            print(f"쓸 수 있는 이름: {', '.join(n for n, _ in sources)}", file=sys.stderr)
            sys.exit(2)
        sources = tuple((n, f) for n, f in sources if n in want)
        print(f"[--only] {', '.join(n for n, _ in sources)}만 실행")

    failed = []
    for name, fn in sources:
        try:
            got = fn(today)
            for g in got:
                g.setdefault("source", name)  # 요약의 '주관기관' 칸에 쓴다
            items.extend(got)
            print(f"[{name}] 수집 {len(got)}건")
        except Exception as e:  # 소스 하나가 죽어도 나머지는 계속
            errors.append(f"{name}: {type(e).__name__} {e}")
            failed.append((name, fn))
            print(f"[{name}] 실패: {e}", file=sys.stderr)

    # IDEC·한국장학재단·잡알리오는 깃허브 러너에서 가끔 응답이 끊긴다(IDEC 8일 중 3일 timeout).
    # 몇 초 뒤 재시도로는 안 풀려서, 다른 소스를 다 돈 뒤(수십 분 뒤) 한 번 더 시도한다.
    for name, fn in failed:
        try:
            got = fn(today)
            for g in got:
                g.setdefault("source", name)
            items.extend(got)
            errors = [e for e in errors if not e.startswith(f"{name}:")]
            print(f"[{name}] 재시도 성공 — 수집 {len(got)}건")
        except Exception as e:
            print(f"[{name}] 재시도도 실패: {e}", file=sys.stderr)

    before = len(items)
    items = dedup_contests(items)
    if before != len(items):
        print(f"[중복 합침] 공모전 {before - len(items)}건")
    before = len(items)
    items = dedup_scholars(items)
    if before != len(items):
        print(f"[중복 합침] 장학 {before - len(items)}건")
    before = len(items)
    items = opportunities.dedup(items)
    if before != len(items):
        print(f"[중복 합침] 인턴 {before - len(items)}건")
    # 같은 글을 두 수집기가 읽는다(학과 게시판은 from_dgu와 from_dgu_contests가 둘 다 본다)
    seen_m, uniq = set(), []
    for i in items:
        k = (i["target"], i["marker"])
        if k not in seen_m:
            seen_m.add(k)
            uniq.append(i)
    items = uniq

    if COLLECT_ONLY:
        print(f"\n[collect-only] 총 {len(items)}건 — 노션 조회·쓰기 없음")
        for i in items:
            if i["target"] == "scholar":
                kind = f"장학/{i['kind']}/{i['eligibility']}"
            else:
                kind = (program_type(i["title"], i["note"]) if i["target"] == "edu"
                        else f"인턴/{i.get('kind')}/{i['eligibility']}" if i["target"] == "intern" else "공모전")
            extra = f" <{i.get('origin', '')}/{i.get('eligibility', '')}>" if i["target"] == "contest" else ""
            print(f"  [{kind}] {i['title']} (마감 {i['deadline'] or '확인필요'}){extra}")
        for e in errors:
            print(f"  ⚠️ {e}")
        return

    edu_markers, edu_titles = existing_rows(EDU_DB, "교육명")
    try:
        sch_markers, sch_titles = existing_rows(SCHOLAR_DB, "장학명")
    except urllib.error.HTTPError as e:
        # 장학 DB에 통합이 연결 안 됐어도 교육·공모전은 계속 처리한다.
        errors.append(f"장학 DB 접근 실패(통합 연결 확인): HTTP {e.code}")
        sch_markers, sch_titles = set(), None
    try:
        int_markers, int_titles = existing_rows(INTERN_DB, "공고명")
    except urllib.error.HTTPError as e:
        errors.append(f"인턴 DB 접근 실패(통합 연결 확인): HTTP {e.code}")
        int_markers, int_titles = set(), None
    try:
        contest_markers, contest_titles = existing_rows(CONTEST_DB, "대회명")
    except urllib.error.HTTPError as e:
        # 공모전 DB에 통합이 연결 안 됐어도 교육 쪽은 계속 처리한다.
        errors.append(f"공모전 DB 접근 실패(통합 연결 확인): HTTP {e.code}")
        contest_markers, contest_titles = set(), None

    try:
        booked = booked_periods()
    except Exception as e:  # 충돌 표시는 부가 정보라 실패해도 등록은 계속한다
        errors.append(f"신청완료 일정 조회 실패: {type(e).__name__} {e}")
        booked = []

    tomb = load_tombstones(today)
    reg = load_registered(today)
    live = edu_markers | sch_markers | int_markers | contest_markers
    if not any("접근 실패" in e for e in errors):  # DB 하나라도 못 읽었으면 '사라짐' 판정을 하지 않는다
        gone = [m for m in reg if m not in live and m not in tomb]
        for m in gone:
            tomb[m] = today
        if gone:
            print(f"[정리 기록] 사람이 지운 행 {len(gone)}건 — 다시 등록하지 않음")
    for m in live:  # 처음 돌 때 지금 있는 행을 전부 기록해 두고, 이후 사라지면 위에서 잡는다
        reg.setdefault(m, today)
    known = {
        "edu": (edu_markers, edu_titles),
        "contest": (contest_markers, contest_titles),
        "scholar": (sch_markers, sch_titles),
        "intern": (int_markers, int_titles),
    }
    new = []
    for i in items:
        markers, titles = known[i["target"]]
        if i["marker"] in tomb:  # 예전에 지난 항목으로 정리한 글 — 다시 넣지 않는다
            continue
        if titles is None:  # 해당 DB에 통합이 연결 안 됨 — 그 종류만 건너뛴다
            continue
        if not is_known(i, markers, titles):
            if i["target"] == "edu" and (c := conflicts(i, booked)):
                i["note"] = f"{c} · {i['note']}"
            new.append(i)

    print(f"\n[{today}] 수집 {len(items)}건 / 신규 {len(new)}건" + (" (dry-run: 등록 안 함)" if DRY else ""))
    for i in new:
        if not DRY:
            add_row(i)
            reg[i["marker"]] = today
        if i["target"] == "scholar":
            kind = f"장학/{i['kind']}/{i['eligibility']}"
        else:
            kind = (program_type(i["title"], i["note"]) if i["target"] == "edu"
                        else f"인턴/{i.get('kind')}/{i['eligibility']}" if i["target"] == "intern" else "공모전")
        print(f"  {'· 미리보기' if DRY else '→ 등록'}: [{kind}] {i['title']} (마감 {i['deadline'] or '확인필요'})")

    # 공유용 DB 미러링 — 교육 항목만, 개인 정보 없이. 통합 연결 안 됐으면 조용히 건너뛴다.
    try:
        share_markers, share_titles = existing_rows(SHARE_DB, "교육명", note_prop="안내")
        # 링커리어 교육은 학원 광고가 섞여 공유용으로는 내보내지 않는다(개인 DB에서 사람이 고른다)
        share_new = [i for i in items if i["target"] == "edu" and not i["marker"].startswith("LINKAREER:")
                     and i.get("eligibility") != "대상아님" and not is_known(i, share_markers, share_titles)]
        for i in share_new:
            if not DRY:
                add_share_row(i)
        print(f"[공유용] 신규 {len(share_new)}건" + (" (dry-run)" if DRY else " 미러링"))
    except urllib.error.HTTPError as e:
        errors.append(f"공유용 DB 접근 실패(통합 연결 확인): HTTP {e.code}")
        print(f"[공유용] 통합 연결 안 됨 (HTTP {e.code}) — 개인 DB는 정상 처리됨", file=sys.stderr)

    # 신청완료 교육 → 실행 캘린더 미러 (사람이 상태를 '✅ 신청완료'로 바꾼 건만)
    try:
        cal_added = mirror_applied_to_calendar()
        for t, s, e in cal_added:
            span = s if s == e or not e else f"{s}~{e}"
            print(f"  {'· 미리보기' if DRY else '→ 캘린더'}: {t} ({span or '날짜미상'})")
        print(f"[캘린더] 신청완료 미러 {len(cal_added)}건" + (" (dry-run)" if DRY else ""))
    except urllib.error.HTTPError as e:
        errors.append(f"캘린더 미러 실패: HTTP {e.code}")
        print(f"[캘린더] 실패 (HTTP {e.code})", file=sys.stderr)

    # 지난 항목 정리 (교육·공모전·장학·공유 DB → 휴지통)
    try:
        removed = cleanup_expired(today, tomb)
        save_tombstones(tomb)
        save_registered(reg)
        for t, why in removed:
            print(f"  {'· 삭제예정' if DRY else '🗑 삭제'}: {t[:40]} ({why})")
        print(f"[정리] 지난 항목 {len(removed)}건" + (" (dry-run)" if DRY else " 휴지통"))
    except urllib.error.HTTPError as e:
        errors.append(f"정리 실패: HTTP {e.code}")
        print(f"[정리] 실패 (HTTP {e.code})", file=sys.stderr)

    # 기존 장학 행 다시 판정
    try:
        for t, what in refresh_scholars(items):
            print(f"  {'· 미리보기' if DRY else '✎ 장학 갱신'}: {t[:50]} ({what})")
    except urllib.error.HTTPError as e:
        errors.append(f"장학 행 갱신 실패: HTTP {e.code}")

    # 직접 넣은 공고(링크만 붙인 행) 채우기
    try:
        for t, v in enrich_manual_contests(today):
            print(f"  {'· 미리보기' if DRY else '✎ 채움'}: {t[:50]} → 참가 {v}")
    except urllib.error.HTTPError as e:
        errors.append(f"직접 추가 행 채우기 실패: HTTP {e.code}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(render_summary(new, len(items), errors))

    # 소스가 전부 죽으면 실패로 알린다 (일부 실패는 통과)
    if len(errors) >= len(sources):
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode()[:500]}", file=sys.stderr)
        sys.exit(1)
