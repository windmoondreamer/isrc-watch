"""장학·지원금 수집 — 학교 장학공지 하나만 보던 구조를 넓힌다.

출처마다 맡는 몫이 다르다:
  드림스폰        장학 집계 사이트. 매일 갱신, 상세에 신청자격·소득·전공 기준이 구조화돼 있다.
  한국장학재단 CSV 공공데이터포털 '학자금지원정보(대학생)' — 지자체·민간재단·대학 장학 약 2천 건,
                  매월 갱신. 모집기간이 있어 '지금 열린 것'과 '작년 이맘때 열렸던 것(곧 다시 열림)'을
                  같이 뽑을 수 있다. 장학은 해마다 같은 시기에 돌아오므로 비수기(12월)에 특히 쓸모 있다.
  교내 게시판      watch.from_dgu_contests가 자동 탐색한 게시판 전체에서 장학 글을 같이 건진다.

판정은 출처와 상관없이 judge() 하나로 한다(PROFILE 기준).
"""
import csv
import html
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131 Safari/537.36"

# 본인 기준값 — user/scholarship_profile 메모와 같은 값. 바뀌면 여기만 고친다.
PROFILE = {
    "tier": 7,             # 학자금 지원구간
    "semesters": (6, 7),   # 이수 학기(2026-2 끝) / 다음 학기(2027-1). 공고마다 기준 시점이 달라 둘 다 받는다
    "field": "공학계열",
    "school": "4년제",
    "gpa": 3.66,           # 누적 평점(4.5 만점, 2026 여름까지 — 졸업요건 메모). 학기별 평점은 모름
    "region": "서울",      # 연고 지역(주민등록·출신). 사용자 확인 2026-12-18. 구 단위는 모름
}
SEOUL_GU = ("종로|중구|용산|성동|광진|동대문|중랑|성북|강북|도봉|노원|은평|서대문|마포|양천|강서|구로|금천|"
            "영등포|동작|관악|서초|강남|송파|강동")
PLACE_RE = re.compile(r"[가-힣]{1,6}(?:특별자치도|특별자치시|광역시|특별시|도|시|군|구)(?![가-힣]*(?:장학|재단|대학|학교))|"
                      r"(?:경기|강원|충북|충남|전북|전남|경북|경남|제주|부산|대구|인천|광주|대전|울산|세종|"
                      r"충청|전라|경상)(?:도|지역|권)?")


NOT_PLACE = {"게시", "개시", "표시", "제시", "실시", "수시", "동시", "즉시", "일시", "당시", "도시", "필수", "기구", "연구",
             "요구", "추구", "청구", "지구", "가구", "도구", "학군", "부도", "제도", "정도", "지도", "용도", "한도", "시도"}


def region_verdict(region, text=""):
    """지역 요건 → (해당여부, 이유) 또는 None(서울 연고라 막지 않음). 본인 연고는 서울(구는 모름).

    서울 여부는 요건 문구(region)만 본다 — 본문엔 학교 주소 '서울특별시 중구'가 늘 붙어 있다.
    요건 문구에 지명이 없으면 본문에서 '○○시 거주·출신' 꼴만 찾는다('게시'의 '시' 같은 오인 방지)."""
    if "서울" in region:
        gu = re.search(rf"(?:{SEOUL_GU})구", region)
        if gu:
            return "연고필요", f"서울 {gu.group(0)} 연고 요건 — 본인 주민등록 구 확인"
        return None
    places = [m.group(0) for m in PLACE_RE.finditer(region)]
    if not places:
        rm = CAMPUS_REGION_RE.search(text[:1500])
        if rm and "서울" in rm.group(0):
            return None
        places = [m.group(0) for m in PLACE_RE.finditer(rm.group(0))] if rm else []
    places = [p for p in places if len(p) >= 2 and p not in NOT_PLACE]
    if places:
        return "대상아님", f"지역 요건: {places[0]} (본인 연고 서울)"
    return "연고필요", f"지역 요건 불명확: {region[:60]} — 공고 확인"
# 지원구간 → 중위소득 % (한국장학재단 구간표: 6구간=130%, 7구간=150%, 8구간=200%)
TIER_MEDIAN = {1: 30, 2: 50, 3: 70, 4: 90, 5: 100, 6: 130, 7: 150, 8: 200, 9: 300}

TIER_RE = re.compile(r"(\d{1,2})\s*(?:구간|분위)\s*(?:이하|이내|까지)")
MEDIAN_RE = re.compile(r"중위소득\s*(\d{2,3})\s*%\s*(?:이하|이내|미만)")
PRIORITY_RE = re.compile(r"우선|우대|가점")
# 본인이 갖지 않은(또는 모르는) 신분 요건. 있으면 '특정자격'으로 따로 둔다 — 버리지는 않는다.
SPECIAL_RE = re.compile(
    r"특기자|장애|다문화|탈북|북한이탈|새터민|보훈|국가유공|유공자|기초생활|수급자|차상위|한부모|조손|"
    r"농어촌|농업인|어업인|귀농|자립준비|보호종료|아동양육시설|순직|건설근로자|화물|교통사고|피해가정|유가족|"
    r"재일|재외동포|동포|외국인|유학생|종단|불자|신도|신자|교인|선교|목회|운동선수|체육특기|예술특기|"
    r"군인\s*자녀|경찰\s*자녀|소방\S*\s*자녀|직원\s*자녀|조합원|회원\s*자녀|미혼모|청소년\s*쉼터|가족돌봄|희귀질환|"
    r"고시|공인회계사|전문자격|의무복무|부사관|ROTC|학군|"
    # 종친·종교·환우·향우회 장학 — 기관명이나 자격 문구에 이런 말이 있으면 아무나 못 낸다
    r"[가-힣]씨\s*(?:성|대종|종친|종중|문중|화수)|[가-힣]{1,2}씨\s*성을|종친|문중|대종회|화수회|교회|노회|신학|세례|새가족|"
    r"동국가족|소아암|백혈병|뇌전증|환아|질환|향우|탈락자\s*중|수급자|차상위")
# 학부 재학생이 아닌 대상만 받는 공고
NOT_UNDERGRAD_RE = re.compile(r"(?:신입생|입학생|입학\s*예정자?|편[·ㆍ]?입학|석[·ㆍ]?박사|대학원생|신학대학원)(?![^\n]{0,15}(?:또는|및|,|·)\s*(?:재학|[2-4]\s*학년))")
UNDERGRAD_RE = re.compile(r"대학생|청년|학부|재학생|[2-4]\s*(?:~\s*[2-4]\s*)?학년|학부생")
LOWINC_RE = re.compile(r"가정형편|저소득|어려운|경제적\s*(?:도움|지원이\s*필요)")
REGION_SPLIT = "지역연고"


def get(url, data=None, timeout=45, tries=3):
    """공공데이터포털은 깃허브 러너에서 가끔 응답이 늦다 — 간격을 늘려 가며 세 번 시도한다."""
    for n in range(tries):
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None,
                                     headers={"User-Agent": UA})
        try:
            return urllib.request.urlopen(req, timeout=timeout).read()
        except urllib.error.HTTPError:
            raise
        except Exception:
            if n == tries - 1:
                raise
            time.sleep(10 * (n + 1))


def text_of(raw):
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S)
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"[ \t\xa0]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()


# '평점평균 4.0 이상', '직전학기 성적 3.5/4.5 이상', '학점 3.3 이상' (4.3 만점 표기는 드물어 4.5 만점으로 본다)
GPA_RE = re.compile(r"(?:평점\s*평균|평균\s*평점|평점|학점|성적|GPA)[^0-9\n]{0,20}?([2-4]\.\d{1,2})\s*(?:/\s*4\.5\s*)?(?:점\s*)?이상", re.I)


def judge(*, school="", year="", field="", income="", special="", region="", text=""):
    """(해당여부, 근거). 구조화 칸을 받으면 그 칸만 보고, 없으면 text 전체를 본다.

    순서: 대상아님(학교·학년·전공·소득) > 특정자격 > 연고필요 > 지원가능.
    '지원가능'은 막는 조건을 하나도 못 찾았다는 뜻이지 합격 보장이 아니다 — 근거 문구를 같이 남긴다."""
    why = []
    if school and not re.search(r"4년제|대학생|청년|일반인|해당없음|제한없음|전체", school):
        return "대상아님", f"학교 구분: {school[:30]}"
    if year and not re.search(r"해당없음|제한없음|전체", year):
        sem = [int(x) for x in re.findall(r"대학(\d)학기", year)]
        if sem and not any(s in sem for s in PROFILE["semesters"]) and not ("8학기이상" in year and max(PROFILE["semesters"]) >= 8):
            return "대상아님", f"학기 조건: {','.join(map(str, sorted(set(sem))))}학기"
    if field and not re.search(r"공학|제한없음|해당없음|전체|이공", field):
        return "대상아님", f"전공 조건: {field[:40]}"
    who = special or text
    if NOT_UNDERGRAD_RE.search(who) and not UNDERGRAD_RE.search(who):
        return "대상아님", f"학부 재학생 대상 아님({NOT_UNDERGRAD_RE.search(who).group(0)})"
    if re.search(r"석[·ㆍ]?박사|대학원", who) and not re.search(r"학부|대학생|학사|[2-4]\s*학년", who):
        return "대상아님", "대학원생 대상"
    other = re.search(r"([가-힣]{2,10})(?:대학교|대)\s*(?:재학생|학생|학부생|출신|소속)", who)
    if other and "동국" not in other.group(1) and not re.search(r"전국|4년제|국내|소재", other.group(1)):
        return "대상아님", f"다른 학교 대상({other.group(0)})"
    if re.search(r"관악회|서울대", who):
        return "대상아님", "다른 학교 동문회 장학"
    inc = income or text
    for m in TIER_RE.finditer(inc):
        need = int(m.group(1))
        if need > 10:  # '59구간' 같은 오타
            continue
        if PRIORITY_RE.search(inc[m.end():m.end() + 25]):
            why.append(f"{need}구간 이하 우선선발(자격 아님)")
            continue
        if need < PROFILE["tier"]:
            return "대상아님", f"{need}구간 이하 요구 (본인 {PROFILE['tier']}구간)"
        why.append(f"{need}구간 이하 — 해당")
        break
    else:
        m = MEDIAN_RE.search(inc)
        if m:
            pct, mine = int(m.group(1)), TIER_MEDIAN[PROFILE["tier"]]
            if pct < TIER_MEDIAN[PROFILE["tier"] - 1]:
                return "대상아님", f"중위소득 {pct}% 이하 요구 (본인 {PROFILE['tier']}구간≈{mine}%)"
            why.append(f"중위소득 {pct}% 이하" + (" — 경계, 확인 필요" if pct < mine else " — 해당"))
    sp = SPECIAL_RE.search(f"{special} {income}")
    if sp:
        return "특정자격", f"'{sp.group(0)}' 요건 — 해당되면 지원"
    if not region:
        rm = CAMPUS_REGION_RE.search(f"{special} {income}")
        region = rm.group(0) if rm else ""
    if region:
        rv = region_verdict(region, text or f"{special} {income}")
        if rv:
            return rv
        why.append("서울 연고 — 해당")
    g = GPA_RE.search(f"{text} {income} {special}")
    if g:
        need = float(g.group(1))
        if 2.0 <= need <= 4.5:
            if need > PROFILE["gpa"] + 0.3:
                return "조건확인", (f"평점 {need} 이상 요구 — 본인 누적 {PROFILE['gpa']}, "
                                   "해당 학기 평점이 기준을 넘는지 확인")
            why.append(f"평점 {need} 이상" + (" — 본인 누적 해당" if need <= PROFILE["gpa"]
                                               else f" — 경계(본인 누적 {PROFILE['gpa']}), 학기 평점 확인"))
    if not why and LOWINC_RE.search(inc):
        return "조건확인", "소득 기준이 '가정형편 곤란' 등 정성 표현 — 본인 7구간이 해당하는지 공고 확인"
    return "지원가능", " · ".join(why) or "막는 조건 없음(공고 원문으로 최종 확인)"


def _date(s):
    m = re.search(r"(20\d\d)\D{1,3}(\d{1,2})\D{1,3}(\d{1,2})", s or "")
    if not m:
        return ""
    try:
        return datetime(*map(int, m.groups())).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _kind(org, title, special_region):
    t = f"{org} {title}"
    if "대출" in t or "금융" in t:
        return "대출"
    if special_region:
        return "지역연고"
    if "한국장학재단" in org or re.search(r"부$|처$|청$|국가", org):
        return "국가"
    return "교외재단"


# ---------- 드림스폰 ----------
DS = "https://www.dreamspon.com"
# 목록 해시태그 중 학부생이 아닌 대상만 있는 글은 버린다
DS_NOT_ME = {"초등학생", "중학생", "고등학생", "대학원생", "전문대", "학교밖청소년"}
DS_ME = {"대학생", "청년", "일반인"}


def ds_section(txt, head):
    m = re.search(r"•\s*" + head + r"\s*\n(.*?)(?=\n•|\n※|\Z)", txt, re.S)
    return m.group(1).strip() if m else ""


def from_dreamspon(today):
    out, page = [], 1
    while page <= 30:
        raw = get(f"{DS}/scholarship/list.html?page={page}").decode("utf-8", "ignore")
        trs = re.findall(r'<td class="td_subject">(.*?)</tr>', raw, re.S)
        open_rows = []
        for tr in trs:
            st = re.search(r'class="state[^"]*">([^<]+)', tr)
            if st and st.group(1).strip() in ("모집중", "마감임박", "모집예정"):
                open_rows.append(tr)
        if not open_rows:  # 열린 글이 앞에 몰려 있다 — 한 쪽 통째로 마감이면 끝
            break
        for tr in open_rows:
            m = re.search(r'view\.html\?idx=(\d+)">(.*?)</a>', tr, re.S)
            if not m:
                continue
            idx, title = m.group(1), html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            tags = set(re.findall(r"<span>#([^<]+)</span>", tr))
            if not tags or "꿀팁" in title or "MOU" in title:  # 사이트 홍보 글
                continue
            if not (tags & DS_ME) and (tags & DS_NOT_ME):
                continue
            org = (re.findall(r"<td>(.*?)</td>", tr) or [""])[0].strip()
            try:
                d = text_of(get(f"{DS}/scholarship/view.html?idx={idx}").decode("utf-8", "ignore"))
                time.sleep(0.3)
            except Exception as e:
                print(f"[드림스폰] {idx} 상세 실패: {e}", file=sys.stderr)
                d = ""
            period = re.search(r"신청기간\s*\n\s*([^\n]+)", d)
            ends = re.findall(r"20\d\d\.\s*\d{1,2}\.\s*\d{1,2}", period.group(1)) if period else []
            deadline = _date(ends[-1]) if ends else ""
            if not deadline:
                dd = re.search(r"D-(\d+)", tr)
                deadline = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=int(dd.group(1)))).strftime("%Y-%m-%d") if dd else ""
            if deadline and deadline < today:
                continue
            target, qual = ds_section(d, "지원대상"), ds_section(d, "신청자격")
            benefit = ds_section(d, "장학혜택")
            src = re.search(r'원문공고.*?href="([^"]+)"', d, re.S)
            region = ""
            if "지역기준" in tags or "[지역기준]" in qual:
                rm = re.search(r"\[지역기준\][^\n]*\n?([^\n\[]*)", qual)
                region = (rm.group(0) if rm else "지역기준").replace("\n", " ")
            field = ""
            fm = re.search(r"\[전공기준\]\s*([^\n]*)", qual)
            if fm:
                field = fm.group(1)
            verdict, why = judge(school=" ".join(tags & (DS_ME | DS_NOT_ME)), field=field,
                                 income=qual, special=f"{title} {qual} {target}", region=region)
            if verdict == "대상아님":  # 외부 집계 글은 학부생이 못 내는 것까지 DB에 쌓을 이유가 없다
                print(f"[드림스폰] 제외: {title[:30]} — {why}")
                continue
            amount = re.search(r"(\d[\d,]*\s*만\s*원|전액)", benefit)
            out.append({
                "target": "scholar",
                "marker": f"DS:{idx}",
                "title": title[:120],
                "core_title": re.sub(r"\(.*?\)|/.*$", "", title).strip()[:120],
                "deadline": deadline,
                "status": "예정" if "모집예정" in tr else "신청중",
                "link": f"{DS}/scholarship/view.html?idx={idx}",
                "eligibility": verdict,
                "kind": _kind(org, title, bool(region)),
                "amount": amount.group(1).replace(" ", "") if amount else "",
                "qualify": f"{why} | 대상: {target[:150]} | 자격: {qual[:600]}",
                "note": f"드림스폰 · {org}" + (f" · 신청 {period.group(1).strip()[:40]}" if period else ""),
            })
        page += 1
    return out


# ---------- 한국장학재단 학자금지원정보(공공데이터포털 파일) ----------
KOSAF_PK = "15028252"


def kosaf_rows():
    """최신 CSV를 받는다. 파일 ID(uddi)가 매달 바뀌어 상세 페이지에서 먼저 읽는다."""
    page = get(f"https://www.data.go.kr/data/{KOSAF_PK}/fileData.do").decode("utf-8", "ignore")
    m = re.search(r"fn_fileDataDown\('%s',\s*'(uddi:[^']+)'" % KOSAF_PK, page)
    if not m:
        raise RuntimeError("공공데이터포털 파일 ID를 못 찾음(페이지 구조 변경)")
    meta = json.loads(get("https://www.data.go.kr/tcs/dss/selectFileDataDownload.do", data={
        "publicDataPk": KOSAF_PK, "publicDataDetailPk": m.group(1), "atchFileId": "",
        "fileDetailSn": "1", "publicDataTyCode": "PR0051"}))
    if not meta.get("status"):
        raise RuntimeError(f"다운로드 거부: {meta.get('error')}")
    raw = get(f"https://www.data.go.kr/cmm/cmm/fileDownload.do?atchFileId={meta['atchFileId']}"
              f"&fileDetailSn={meta['fileDetailSn']}&dataNm=x", timeout=90)
    for enc in ("utf-8-sig", "cp949"):
        try:
            return list(csv.DictReader(io.StringIO(raw.decode(enc))))
        except UnicodeDecodeError:
            continue
    raise RuntimeError("CSV 인코딩을 못 읽음")


def kosaf_judge(r):
    region = r["지역거주여부 상세내용"].strip()
    region = "" if region in ("", "해당없음", "※ 기관확인필요") else region
    special = f"{r['운영기관명']} {r['상품명']} {r['특정자격 상세내용']}"  # 성적 칸은 '장애인은 면제' 같은 예외 문구가 있어 안 본다
    if r["학자금유형구분"] in ("특기자", "장애인"):
        special += f" {r['학자금유형구분']}"
    return judge(school=r["대학구분"], year=r["학년구분"], field=r["학과구분"],
                 income=r["소득기준 상세내용"], special=special, region=region), region


def from_kosaf(today, lookahead=45):
    """지금 열린 것 + 작년 일정대로라면 lookahead일 안에 열릴 것.

    작년 회차 항목은 '예정'으로 넣고 제목에 (예상)을 붙인다 — 날짜는 추정이라 공고로 확인해야 한다.
    예정 항목은 지원가능 판정만 넣는다(지역·특정자격까지 넣으면 수백 건이 된다)."""
    rows = kosaf_rows()
    t0 = datetime.strptime(today, "%Y-%m-%d")
    horizon = (t0 + timedelta(days=lookahead)).strftime("%Y-%m-%d")
    out, seen = [], set()
    # 같은 장학이 해마다 행으로 쌓여 있다 — 최근 회차부터 보고 장학당 한 번만 쓴다
    for r in sorted(rows, key=lambda r: r["모집종료일"], reverse=True):
        start, end = r["모집시작일"].strip()[:10], r["모집종료일"].strip()[:10]
        if not end:
            continue
        org, name = r["운영기관명"].strip(), r["상품명"].strip()
        key = f"{org}:{name}"
        if key in seen:
            continue
        seen.add(key)
        (verdict, why), region = kosaf_judge(r)
        if verdict == "대상아님":
            continue
        status, title, deadline, note_extra = "신청중", f"{org} {name}", end, ""
        if end >= today and start <= horizon:
            status = "신청중" if start <= today else "예정"
        else:
            # 작년 회차: 시작일을 1년 밀어 곧 열리는지 본다
            try:
                ns = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=365)).strftime("%Y-%m-%d")
                ne = (datetime.strptime(end, "%Y-%m-%d") + timedelta(days=365)).strftime("%Y-%m-%d")
            except ValueError:
                continue
            if not (today <= ns <= horizon) or verdict != "지원가능" or end >= today:
                continue
            status, title, deadline = "예정", f"(예상) {org} {name}", ne
            note_extra = f" · 작년 모집 {start}~{end} 기준 추정 — 올해 공고로 날짜 확인"
        amount = re.search(r"(\d[\d,]*\s*만\s*원|전액)", r["지원내역 상세내용"])
        cat = r["운영기관구분"]
        out.append({
            "target": "scholar",
            "marker": f"KOSAF:{org}:{name}"[:80],
            "title": title[:120],
            "core_title": f"{org} {name}"[:120],
            "deadline": deadline,
            "status": status,
            "link": (r["홈페이지 주소"].strip() or "https://www.kosaf.go.kr")[:300],
            "eligibility": verdict,
            "kind": "국가" if "한국장학재단" in org or cat in ("정부", "공공기관") else
                    ("지역연고" if region or cat.startswith("지자체") else "교외재단"),
            "amount": amount.group(1).replace(" ", "") if amount else "",
            "qualify": " | ".join(x for x in (
                why, f"성적: {r['성적기준 상세내용'][:150]}", f"소득: {r['소득기준 상세내용'][:150]}",
                f"자격: {r['특정자격 상세내용'][:200]}", f"지역: {region[:150]}" if region else "",
                f"선발: {r['선발인원 상세내용'][:40]}", f"추천: {r['추천필요여부 상세내용'][:80]}") if x),
            "note": f"한국장학재단 학자금지원정보 · {cat}" + (f" · 모집 {start}~{end}" if not note_extra else "") + note_extra,
        })
    return out


# ---------- 교내 게시판 글 판정 ----------
# 제목·본문에서 지역 요건을 찾는다. 예전엔 '거주'·'출신' 낱말만 봐서 교내장학(전체) 같은 일반 공고까지
# 지역연고로 찍혔다 → 지명 + 요건 동사가 붙어 있을 때만 본다.
CAMPUS_REGION_RE = re.compile(
    r"[가-힣]{1,6}(?:특별자치도|특별자치시|광역시|특별시|도|시|군|구)\s*(?:에\s*)?"
    r"(?:주민등록|거주|출신|소재\s*고교|고교\s*졸업|연고)|지역인재|지역미래")
SCHOLAR_TITLE_RE = re.compile(r"장학|학자금|장학생|생활비\s*지원|등록금\s*지원|주거\s*지원")
SCHOLAR_NOT_RE = re.compile(r"보고서|지급\s*안내|지급\s*완료|결과|합격자|선발자\s*발표|명단|수여식|감사\s*편지|중복지원|예방하세요|"
                            r"반환|환수|공모전|IFC")


def campus_judge(title, body):
    if re.search(r"[\[(]\s*(?:일반)?대학원\s*[\])]|일반대학원", title):
        return "대상아님", "대학원 대상"
    region = CAMPUS_REGION_RE.search(f"{title} {body[:1500]}")
    # 제목에 신분 요건이 있으면 특정자격, 본문은 '자격' 문단 근처만 본다(이중수혜 안내 등 오탐 방지)
    seg = ""
    m = re.search(r"(?:지원\s*자격|신청\s*자격|선발\s*대상|지원\s*대상|신청\s*대상|자격\s*요건)(.{0,300})", body, re.S)
    if m:
        seg = m.group(1)
    return judge(income=f"{title} {seg}", special=f"{title} {seg}",
                 region=region.group(0) if region else "", text=f"{title} {seg}")
