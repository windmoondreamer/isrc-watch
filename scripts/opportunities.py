"""인턴·현장실습과 기술 교육 수집 — 반도체 기관 몇 곳만 보던 구조를 넓힌다.

출처마다 맡는 몫:
  링커리어 인턴   IT/개발·생산/제조·연구/R&D 직무만(서버 필터). 상세 본문으로 지원 자격을 판정한다.
  잡알리오        공공기관 채용 포털. 청년인턴(체험형·채용형) 중 전기·전자·정보통신·연구·기계·재료 분야.
  링커리어 교육   서버 필터가 안 먹고 분야 태그도 광고주가 넓게 달아서, 여러 쪽을 받아 제목으로 거른다.
  교내 게시판     watch.from_dgu_contests가 자동 탐색한 게시판 전체에서 인턴·현장실습·기술교육 글을 같이 건진다.

판정은 출처와 상관없이 judge() 하나로 한다(PROFILE 기준).
"""
import json
import re
import time
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))

# 본인 기준값. 졸업 시점은 졸업요건 현황(2026-2 끝 106/130, 4-1에 캡스톤)에서 잡은 추정치다.
PROFILE = {
    "grad": (2028, 2),   # 졸업 예정(추정) — '2027년 8월 졸업예정자' 같은 조건을 거르는 데 쓴다
    "level": "학부",
}

# ---------- 제목 분류 ----------
INTERN_TITLE_RE = re.compile(r"인턴|현장실습|일경험|interns?hip|co-?op", re.I)
INTERN_NOT_RE = re.compile(
    r"우수사례|공모전|설명회|후기|결과|합격자|명단|수료|보고서|만족도|설문|석사과정\s*현장실습|"
    r"사전직무교육|오리엔테이션|간담회")
EDU_TITLE_RE = re.compile(
    r"교육생|교육\s*과정|교육\s*(?:신청|모집|안내|프로그램)|부트캠프|아카데미|academy|캠프|특강|워크숍|워크샵|"
    r"스쿨|양성\s*과정|과정\s*(?:모집|신청)|겨울학교|여름학교|실습\s*(?:교육|프로그램)|단기\s*강좌|연합교육", re.I)
EDU_NOT_RE = re.compile(
    r"학[·‧ㆍ]?석사|석박사|학위논문|대학원|법정의무|장애인식|예방교육|성희롱|안전교육|오리엔테이션|"
    r"결과|명단|수료식|만족도|설문|조교\s*모집|교직|임용|평생교육\s*프로그램|공모\s*안내|다전공|"
    r"해외연수|단기연수|어학")
# 기술 분야인지 — 전자전기 학부생에게 의미 있는 교육·인턴만 남긴다
TECH_RE = re.compile(
    r"반도체|회로|소자|공정|칩|팹|웨이퍼|패키징|fpga|verilog|rtl|soc|asic|임베디드|embedded|펌웨어|firmware|"
    r"하드웨어|전자|전기|전력|배터리|로봇|자율주행|모빌리티|iot|센서|제어|통신|rf|신호처리|"
    r"\bai\b|ai[⁺+ ·]|인공지능|머신러닝|딥러닝|llm|데이터|빅데이터|sw|소프트웨어|개발|개발자|프로그래밍|코딩|"
    r"클라우드|보안|해킹|정보보호|백엔드|프론트엔드|풀스택|앱|웹|게임\s*개발|r&d|연구\s*(?:개발|인턴|보조|장비)|엔지니어|engineer|"
    r"기술|생산기술|품질|설비|공학|이공계|stem|dx|디지털|양자|광소자|디스플레이|소재|기계", re.I)
NON_TECH_RE = re.compile(
    r"마케팅|패션|영업|회계|재무|세무|인사|총무|노무|법무|계리|md\b|머천다이|디자이너|브랜딩|홍보|광고|"
    r"사무\s*보조|사무행정|일반행정|행정\s*(?:지원|보조)|간호|조리|관광|항공\s*서비스|cs\b|고객|콘텐츠\s*제작|"
    r"유튜브|영상\s*편집|sns|번역|통역|투자\s*심사|리서치\s*어시스턴트|교학|비서|식품|화장품|스킨케어|뷰티|"
    r"상품\s*기획|리테일|유통|브랜드|사업\s*개발|경영\s*사무|영화|film|피그마|figma|프로파일링|무역|물류|실내건축|건축|웹툰|오퍼레이션|사업\s*기획|\bpm\b|\bpo\b", re.I)


def intern_title(title):
    return bool(INTERN_TITLE_RE.search(title)) and not INTERN_NOT_RE.search(title)


def edu_title(title):
    return bool(EDU_TITLE_RE.search(title)) and not EDU_NOT_RE.search(title)


def tech(title, extra=""):
    """제목(+분야명)이 기술 쪽인가. 비기술 직무 낱말이 제목에 있으면 기술 낱말이 있어도 뺀다
    ('AI 신규사업 PM'·'IT 마케팅')."""
    title = re.sub(r"^\s*(?:\[[^\]]*\]\s*)+", "", title)  # 앞머리 [기관명]의 '연구원'·'개발원'에 속지 않게
    if NON_TECH_RE.search(title):
        return False
    return bool(TECH_RE.search(f"{title} {extra}"))


def intern_kind(text):
    if re.search(r"해외|미국|일본|글로벌\s*인턴|imec", text, re.I):
        return "해외인턴"
    if re.search(r"현장실습|학점\s*인정|일학습병행", text):
        return "현장실습"
    if re.search(r"채용\s*연계|채용형|전환형|정규직\s*전환", text):
        return "채용연계형"
    if re.search(r"연구실|연구소|연구원|r&d|연구\s*인턴", text, re.I):
        return "연구인턴"
    if re.search(r"일경험", text):
        return "일경험"
    if re.search(r"체험형", text):
        return "체험형"
    return "기타"


# ---------- 지원 자격 판정 ----------
GRAD_ONLY_RE = re.compile(r"(?:석사|박사)\s*(?:과정|학위|이상|소지|재학)|박사후|포닥|post-?doc|대학원생", re.I)
UNDERGRAD_OK_RE = re.compile(r"학부생|대학생|재학생|재학\s*중|휴학생|휴학\s*중|[1-4]\s*학년|학점\s*인정|현장실습|"
                             r"졸업\s*유예|이공계\s*학생|대학\s*재학")
HS_ONLY_RE = re.compile(r"고졸|고등학교\s*졸업|특성화고|마이스터고|고교\s*졸업")
# 공공기관 공고의 '취업지원대상자·장애인'은 대개 가점이다. '제한경쟁'일 때만 신분 요건으로 본다.
SPECIAL_RE = re.compile(r"(?:장애인?|취업지원\s*대상자|보훈)\s*(?:제한\s*경쟁|제한|전형|채용)|\(장애|고령|경력\s*단절|"
                        r"북한이탈|외국인\s*(?:전형|유학생)|유학생\s*대상")
# 본문에는 가점 대상 목록(장애인·보훈·북한이탈주민…)이 늘 붙는다. 제한경쟁만 요건으로 본다
BODY_SPECIAL_RE = re.compile(r"(?:장애인?|취업지원\s*대상자|보훈\s*대상자?|북한이탈주민?)\s*(?:만\s*)?(?:제한\s*경쟁|전형으로\s*채용)")
WORKER_ONLY_RE = re.compile(r"재직자\s*(?:대상|만|한정|[_)\]])|직장[인은]\s*(?:대상|무료|교육|과정)|재직\s*중인\s*(?:자|분)|현직자\s*대상")
GRAD_DATE_RE = re.compile(r"(20\d{2})\s*[년.]\s*(\d{1,2})\s*월?\s*(?:이전\s*|까지\s*)?졸업\s*(?:예정|자)")
GRADUATED_RE = re.compile(r"기\s*졸업자|졸업자\s*(?:만|한정|대상)|학사\s*학위\s*(?:소지|취득)\s*자")
FULLTIME_RE = re.compile(r"주\s*5일|풀타임|full[- ]?time|상근|전일제", re.I)


def judge(title, body):
    """(해당여부, 이유). 해당여부 ∈ 지원가능·조건확인·대상아님·특정자격.

    '지원가능'은 막는 조건을 못 찾았고 학부 재학생이 된다는 근거가 있다는 뜻이다.
    근거가 없으면 '조건확인'으로 둔다 — 인턴은 졸업(예정)자만 받는 경우가 많아서다."""
    text = f"{title}\n{body}"
    if SPECIAL_RE.search(title):
        return "특정자격", SPECIAL_RE.search(title).group(0)
    if HS_ONLY_RE.search(title):
        return "대상아님", "고졸 대상"
    if GRAD_ONLY_RE.search(title) and not UNDERGRAD_OK_RE.search(title):
        return "대상아님", f"대학원생 대상({GRAD_ONLY_RE.search(title).group(0)})"
    if WORKER_ONLY_RE.search(title) or re.search(r"재직자만|재직\s*중인\s*(?:자|분)만", body):
        return "대상아님", "재직자 대상"
    undergrad = UNDERGRAD_OK_RE.search(text)
    for m in GRAD_DATE_RE.finditer(text):
        y, mo = int(m.group(1)), int(m.group(2))
        if (y, mo) < PROFILE["grad"] and not undergrad:
            return "대상아님", f"{y}년 {mo}월 졸업예정자까지(본인 졸업 {PROFILE['grad'][0]}.{PROFILE['grad'][1]} 추정)"
    if GRADUATED_RE.search(text) and not undergrad:
        return "대상아님", "졸업자 대상"
    if BODY_SPECIAL_RE.search(body[:2000]) and not undergrad:
        return "특정자격", BODY_SPECIAL_RE.search(body[:2000]).group(0)
    if undergrad and re.search(r"졸업\s*\(?\s*예정\s*\)?\s*자", text) and not re.search(
            r"재학생|재학\s*중|휴학|[1-4]\s*학년|현장실습|학점\s*인정", text):
        return "조건확인", "졸업(예정)자 대상 문구 — 재학생 가능한지 공고 확인"
    if undergrad:
        why = f"재학생 가능 근거: '{undergrad.group(0)}'"
        if FULLTIME_RE.search(text) and "현장실습" not in text:
            why += " · 주5일 근무(학기 중이면 휴학 필요할 수 있음)"
        return "지원가능", why
    if re.search(r"채용\s*연계|채용형|전환형", text):
        return "조건확인", "채용연계형 — 보통 졸업(예정)자 대상, 공고 확인"
    return "조건확인", "재학생 지원 가능 여부가 공고에 안 보임"


# ---------- 링커리어 ----------
LK_INTERN = "https://linkareer.com/list/intern?filterType=CATEGORY&filterBy_categoryIDs={cat}&page={page}"
LK_INTERN_CATS = {100003: "IT/개발", 100006: "생산/제조", 100007: "연구/R&D"}
LK_EDU = "https://linkareer.com/list/education?page={page}"


def _apollo(raw):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', raw, re.S)
    if not m:
        raise ValueError("링커리어 __NEXT_DATA__ 없음 (페이지 구조 변경)")
    return json.loads(m.group(1))["props"]["pageProps"].get("__APOLLO_STATE__", {})


def _close(a, today):
    close = a.get("recruitCloseAt")
    if not close:
        return ""
    d = datetime.fromtimestamp(close / 1000, KST).strftime("%Y-%m-%d")
    # 상시 모집은 먼 미래 날짜(2027-03 이후 몇 년)로 들어온다
    return "" if d > "2030" else d


def _org_prefix(title, org):
    return title if not org or org in title else f"[{org}] {title}"


def from_linkareer_interns(today, fetch, body_of, pages=2):
    out, seen = [], set()
    for cat, cat_name in LK_INTERN_CATS.items():
        for page in range(1, pages + 1):
            st = _apollo(fetch(LK_INTERN.format(cat=cat, page=page)))
            for key, a in st.items():
                if not key.startswith("Activity:") or a.get("id") in seen:
                    continue
                seen.add(a["id"])
                title = (a.get("title") or "").strip()
                org = a.get("organizationName") or ""
                if not title or NON_TECH_RE.search(re.sub(r"^\s*(?:\[[^\]]*\]\s*)+", "", title)):
                    continue
                if re.search(r"정규직|신입|경력|수시\s*채용|공개\s*채용|공채", title) and not INTERN_TITLE_RE.search(title):
                    continue  # 인턴 목록에 섞여 오는 정규 채용
                body = None
                if not tech(title):
                    # '2027년 상반기 체험형 인턴'처럼 제목에 직무가 없는 공고는 본문으로 판단한다
                    body = body_of(a["id"])
                    time.sleep(0.3)
                    if body and len(TECH_RE.findall(body[:2000])) < 3:
                        continue  # 본문을 못 읽었으면(상세 페이지 오류) 버리지 않고 사람에게 넘긴다
                deadline = _close(a, today)
                if deadline and deadline < today:
                    continue
                types = [st.get(r["__ref"], {}).get("name", "") for ri in a.get("recruitInformations") or []
                         for r in (st.get(ri.get("__ref", ""), {}).get("internTypes") or [])]
                if body is None:
                    body = body_of(a["id"])
                    time.sleep(0.3)
                verdict, why = judge(title, body)
                kind = intern_kind(f"{title} {' '.join(types)}")
                out.append({
                    "target": "intern",
                    "marker": f"LINKAREER:{a['id']}",
                    "title": _org_prefix(title, org)[:150],
                    "core_title": title[:120],
                    "org": org,
                    "deadline": deadline,
                    "status": "신청중",
                    "link": f"https://linkareer.com/activity/{a['id']}",
                    "eligibility": verdict,
                    "kind": kind,
                    "field": cat_name,
                    "qualify": why + (f" | {body[:300]}" if body else " | 상세 본문을 못 읽음 — 공고 확인"),
                    "note": " · ".join(x for x in ("링커리어 인턴", "/".join(t for t in types if t),
                                                   "" if deadline else "⚠️마감일은 공고 확인 필요") if x),
                })
    return out


def norm_key(s):
    return re.sub(r"[^0-9a-z가-힣]", "", s.lower())


def from_linkareer_edu(today, fetch, body_of, pages=6):
    out, seen, seen_title, per_org = [], set(), set(), {}
    for page in range(1, pages + 1):
        st = _apollo(fetch(LK_EDU.format(page=page)))
        for key, a in st.items():
            if not key.startswith("Activity:") or a.get("id") in seen:
                continue
            seen.add(a["id"])
            title = (a.get("title") or "").strip()
            cats = [st.get(c.get("__ref", ""), {}) for c in a.get("categories") or []]
            names = " ".join(c.get("name", "") for c in cats)
            if not title or NON_TECH_RE.search(title):
                continue
            # 분야 태그는 광고주가 넓게 단다(CATIA 과정에 '반도체'). 제목이 기술 쪽이어야 한다
            if not tech(title):
                continue
            org = a.get("organizationName") or ""
            okey = norm_key(org)
            if per_org.get(okey, 0) >= 2:
                continue  # 같은 학원이 ID만 바꿔 같은 광고를 여러 개 올린다
            tkey = norm_key(re.sub(r"\[.*?\]|\(.*?\)|[❗★｜|]", "", title))[:20]
            if tkey in seen_title:
                continue
            seen_title.add(tkey)
            per_org[okey] = per_org.get(okey, 0) + 1
            deadline = _close(a, today)
            if deadline and deadline < today:
                continue
            body = body_of(a["id"])
            time.sleep(0.3)
            verdict, why = judge(title, body)
            out.append({
                "target": "edu",
                "marker": f"LINKAREER:{a['id']}",
                "title": f"{_org_prefix(title, org)[:110]} (링커리어)",
                "core_title": title[:120],
                "deadline": deadline,
                "status": "신청중",
                "link": f"https://linkareer.com/activity/{a['id']}",
                "eligibility": verdict,
                "note": " · ".join(x for x in (f"링커리어 교육 {names}".strip(), f"해당 {verdict}: {why}",
                                               "" if deadline else "⚠️마감일은 공고 확인 필요") if x),
            })
    return out


# ---------- 잡알리오(공공기관 청년인턴) ----------
JA = "https://job.alio.go.kr"
# 청년인턴(체험형)=R1060, (채용형)=R1070 / 분야: 기계·재료·전기전자·정보통신·연구
JA_LIST = (JA + "/recruit.do?pageNo={page}&pageSet=50&ing=2&work_type=R1060&work_type=R1070"
           "&detail_code=R600015&detail_code=R600016&detail_code=R600019&detail_code=R600020&detail_code=R600025")
JA_ROW_RE = re.compile(
    r'recruitview\.do\?idx=(\d+)"[^>]*>([^<]+)</a>.*?<td>([^<]+)</td>.*?<td>(.*?)</td>\s*<td>(.*?)</td>\s*'
    r'<td>([\d.]+)</td>\s*<td>\s*([\d.]+)', re.S)


def _ja_date(s):
    y, m, d = s.split(".")
    return f"{2000 + int(y) if len(y) == 2 else int(y):04d}-{int(m):02d}-{int(d):02d}"


def from_jobalio(today, fetch, text_of, pages=2):
    out = []
    for page in range(1, pages + 1):
        raw = fetch(JA_LIST.format(page=page))
        rows = JA_ROW_RE.findall(raw)
        if not rows:
            break
        for idx, title, org, place, wtype, posted, close in rows:
            title, org = " ".join(title.split()), " ".join(org.split())
            if NON_TECH_RE.search(title):
                continue
            # 고용형태 필터에 인턴을 걸어도 '신입직 채용'·'1차 공개채용'처럼 정규직 공채가 같이 온다
            if not re.search(r"인턴|체험형|현장실습|일경험", title):
                continue
            wtype = " ".join(re.sub(r"<[^>]+>", " ", wtype).split())
            deadline = _ja_date(close)
            if deadline < today:
                continue
            link = f"{JA}/recruitview.do?idx={idx}"
            try:
                body = text_of(fetch(link))[:6000]
                time.sleep(0.3)
            except Exception:
                body = ""
            verdict, why = judge(title, body)
            out.append({
                "target": "intern",
                "marker": f"JOBALIO:{idx}",
                "title": _org_prefix(title, org)[:150],
                "core_title": title[:120],
                "org": org,
                "deadline": deadline,
                "status": "신청중",
                "link": link,
                "eligibility": verdict,
                "kind": intern_kind(f"{title} {wtype}"),
                "field": "공공기관",
                "qualify": why + (f" | {body[:300]}" if body else ""),
                "note": " · ".join(x for x in ("잡알리오", wtype, " ".join(re.sub(r"<[^>]+>", " ", place).split()),
                                               f"게시 {_ja_date(posted)}") if x),
            })
    return out


def _body_key(t):
    return re.sub(r"[^0-9a-z가-힣]", "", re.sub(r"\(.*?\)|\[.*?\]|『|』|모집|안내", "", t.lower()))


def _org_key(t):
    m = re.search(r"\[([^\]]+)\]", t)
    o = (m.group(1) if m else "").lower().replace("엘지", "lg")
    return re.sub(r"\(주\)|㈜|주식회사|[^0-9a-z가-힣]", "", o)


def same_posting(a, b):
    """'[엘지마그나이파워트레인] 채용비연계형 인턴사원 모집 (R&D_…)'와 '[lg마그나] [LG마그나] 채용비연계형 …'처럼
    출처마다 기관명 표기가 달라도 같은 공고로 본다: 꾸밈을 뺀 본문이 같고, 기관명 하나가 다른 쪽의 앞부분이면 같다."""
    ba, bb = _body_key(a), _body_key(b)
    if len(ba) < 4 or ba != bb:
        return False
    oa, ob = _org_key(a), _org_key(b)
    return not oa or not ob or oa.startswith(ob) or ob.startswith(oa)


def dedup(items):
    """출처가 달라도 같은 인턴 공고면 하나만 남긴다(교내 글이 이긴다 — 학교 추천·안내가 붙어 있다).

    같은 공고로 보는 경우: (1) 꾸밈을 뺀 제목이 같다, (2) 한쪽 기관명이 다른 쪽 제목에 있고 마감일이 같다."""
    def key(t):
        return re.sub(r"[^0-9a-z가-힣]", "", re.sub(r"\(.*?\)|\[.*?\]|『|』|모집|안내", "", t.lower()))
    rank = {"DGU": 0, "JOBALIO": 1, "LINKAREER": 2}
    pool = sorted((i for i in items if i["target"] == "intern"),
                  key=lambda i: rank.get(i["marker"].split(":")[0], 3))
    kept = []
    for it in pool:
        dup = None
        for k in kept:
            if key(it["title"]) == key(k["title"]) and same_posting(it["title"], k["title"]):
                dup = k
            elif it["deadline"] and it["deadline"] == k["deadline"]:
                for a, b in ((it, k), (k, it)):
                    org = re.sub(r"\(주\)|㈜|주식회사|\s", "", a.get("org") or "")
                    if len(org) >= 2 and org in re.sub(r"\s", "", b["title"]):
                        dup = k
            if dup:
                break
        if dup:
            dup["note"] = f"{dup['note']} · 다른 출처: {it['link']}"
        else:
            kept.append(it)
    return [i for i in items if i["target"] != "intern"] + kept
