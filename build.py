"""SQLite → data.json 생성. profile.yaml 기준으로 스코어를 계산한다."""

import gzip
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import yaml

# Windows 기본 stdout 인코딩(cp949)에서 한글 출력이 죽는 것을 막는다
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DB = "linkareer.db"
PROFILE = "profile.yaml"
OUT = "data.json"
KST = timezone(timedelta(hours=9))

WEIGHTS = [
    ("keywords_high", 3),
    ("keywords_mid", 2),
    ("keywords_low", 1),
    ("keywords_penalty", -3),
    ("keywords_ad_penalty", -6),
]


def strip_html(html):
    if not html:
        return ""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
    )
    return re.sub(r"\s+", " ", text).strip()


_word_re = {}


def matches(pat, text):
    """짧은 영문 약어는 단어 경계를 지켜 찾는다.

    'AI' 를 그냥 부분문자열로 찾으면 AIRLINE·CHAIR 가, 'IR' 은 DIRECTOR·HIRING 이,
    'VC'·'PE' 는 온갖 영문 사명이 걸린다. 한글은 이런 문제가 없어 그대로 둔다.
    """
    if not text:
        return False
    if pat.isascii():
        r = _word_re.get(pat)
        if r is None:
            r = _word_re[pat] = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(pat)}(?![A-Za-z0-9])", re.I)
        return r.search(text) is not None
    return pat in text


def classify(row, roots, leaf_names, rules):
    """업종 하나를 정한다. 규칙이 먼저, 없으면 대분류, 그것도 없으면 '미상'."""
    org = row["organization_name"] or ""
    title = row["title"] or ""
    otype = row["organization_type"] or ""

    for r in rules:
        if any(matches(o, org) for o in r.get("orgs") or []):
            return r["name"]
        if any(matches(t, title) for t in r.get("titles") or []):
            return r["name"]
        if otype and otype in (r.get("org_types") or []):
            return r["name"]
        # 오분류를 부르는 태그가 붙어 있으면 업종 태그만으로는 판정하지 않는다
        if leaf_names & set(r.get("except_names") or []):
            continue
        if roots & set(r.get("roots") or []):
            return r["name"]
        if leaf_names & set(r.get("industry_names") or []):
            return r["name"]

    # 규칙이 이미 자기 이름으로 가져간 대분류는 폴백에서 쓰지 않는다.
    # (예외 때문에 규칙을 건너뛴 건이 '은행·금융업' 이라는 이름으로 새어나와
    #  '투자·금융' 과 뜻이 겹치는 칩이 하나 더 생기는 것을 막는다.)
    claimed = set()
    for r in rules:
        claimed |= set(r.get("roots") or [])
    usable = roots - claimed
    if usable:
        return sorted(usable)[0]
    return "미상"


def score(row, body, profile):
    """스코어와 매칭 근거를 함께 반환 — 대시보드에서 이유를 보여주기 위함."""
    title = row["title"] or ""
    org = row["organization_name"] or ""
    bonus = profile["bonus"]
    tmul = bonus.get("title_multiplier", 2)

    total, matched = 0, []
    for key, w in WEIGHTS:
        for kw in profile.get(key) or []:
            in_title = matches(kw, title)
            in_body = matches(kw, body) or matches(kw, org)
            if not (in_title or in_body):
                continue
            total += w * tmul if in_title else w
            matched.append({"k": kw, "w": w, "t": 1 if in_title else 0})

    total += (profile.get("type_bonus") or {}).get(row["type_name"], 0)

    org_hit = next((o for o in profile.get("known_orgs") or [] if matches(o, org)), None)
    if org_hit:
        total += bonus.get("known_org", 2)

    now = time.time() * 1000
    close = row["recruit_close_at"]
    if close and (close - now) / 86400000 >= 7:
        total += bonus.get("enough_time", 1)
    created = row["created_at"]
    if created and (now - created) / 86400000 <= 3:
        total += bonus.get("fresh", 1)

    return total, matched, org_hit


def build():
    if not os.path.exists(DB):
        sys.exit("linkareer.db 가 없습니다. 먼저 `python collect.py --full` 을 실행하세요.")
    with open(PROFILE, encoding="utf-8") as f:
        profile = yaml.safe_load(f)

    preview_chars = (profile.get("output") or {}).get("preview_chars", 400)
    threshold = (profile.get("output") or {}).get("match_threshold", 15)

    conn = sqlite3.connect(DB, timeout=120)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id,title,organization_name,type_name,activity_type_id,created_at,"
        "recruit_start_at,recruit_close_at,start_date,close_date,view_count,"
        "scrap_count,reply_count,homepage_url,detail_text,url,first_seen_at,"
        "organization_type,industry_ids "
        "FROM activities WHERE is_open=1"
    ).fetchall()

    # 소분류 업종 id → (이름, 대분류)
    ind_map = {r["id"]: (r["name"], r["root"])
               for r in conn.execute("SELECT id,name,root FROM ref_industries")}
    rules = profile.get("industry_rules") or []

    now = time.time() * 1000
    items, not_fetched, image_only = [], 0, 0
    for r in rows:
        body = strip_html(r["detail_text"])
        # 본문이 통째로 포스터 이미지인 공고가 꽤 있다. 받아오긴 했으나
        # 뽑아낼 글자가 없어 본문 검색에 걸리지 않는다. 둘을 구분해서 센다.
        img_only = bool(r["detail_text"]) and not body
        if img_only:
            image_only += 1
        elif not body:
            not_fetched += 1
        sc, matched, org_hit = score(r, body, profile)

        roots, leaf_names = set(), set()
        for i in (r["industry_ids"] or "").split(","):
            hit = ind_map.get(int(i)) if i.strip().isdigit() else None
            if hit:
                leaf_names.add(hit[0])
                roots.add(hit[1])
        ind = classify(r, roots, leaf_names, rules)

        close = r["recruit_close_at"]
        days_left = int((close - now) // 86400000) if close else None
        # 게시 시각 기준. first_seen_at 을 쓰면 최초 일괄 수집 때
        # 전 건이 "신규"가 되고 heat 이 스크랩수와 같아져 무의미해진다.
        posted = r["created_at"] or r["first_seen_at"] or now
        age_days = max((now - posted) / 86400000, 0)

        items.append({
            "id": r["id"],
            "t": r["title"],
            "o": r["organization_name"],
            "c": r["type_name"],
            "ind": ind,
            "ot": r["organization_type"] or "미상",
            "sd": r["start_date"],
            "cd": r["close_date"],
            "v": r["view_count"] or 0,
            "s": r["scrap_count"] or 0,
            "r": r["reply_count"] or 0,
            "u": r["url"],
            "hp": r["homepage_url"],
            "created": r["created_at"],
            "score": sc,
            "kw": matched,
            "org_hit": org_hit,
            "days_left": days_left,
            "heat": round((r["scrap_count"] or 0) / max(age_days, 1), 2),
            "is_new": 1 if age_days <= 1 else 0,
            "img": 1 if img_only else 0,
            "p": body[:preview_chars],
        })

    items.sort(key=lambda x: -x["score"])

    # 같은 회사가 올린 공고 수. 대시보드가 회사별로 묶을 때 쓴다.
    org_n = Counter(i["o"] or "" for i in items)
    for i in items:
        i["on"] = org_n[i["o"] or ""]

    meta = {
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "generated_ms": int(now),
        "count": len(items),
        "not_fetched": not_fetched,
        "image_only": image_only,
        "threshold": threshold,
        "types": sorted({i["c"] for i in items}),
        "unknown_industry": sum(1 for i in items if i["ind"] == "미상"),
    }
    payload = {"meta": meta, "items": items}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    with open(OUT, "w", encoding="utf-8") as f:
        f.write(raw)
    # 대시보드가 5분마다 폴링하는 경량 파일 (data.json 전체를 다시 받지 않기 위함)
    with open("meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    with gzip.open(OUT + ".gz", "wt", encoding="utf-8", compresslevel=6) as f:
        f.write(raw)

    mb = len(raw.encode("utf-8")) / 1024 / 1024
    gz = os.path.getsize(OUT + ".gz") / 1024 / 1024
    print(f"data.json 생성: {len(items)}건, {mb:.1f}MB (gzip {gz:.1f}MB)")
    if not_fetched:
        print(f"  본문 미수집 {not_fetched}건 — collect.py --full 로 마저 받을 수 있음")
    if image_only:
        print(f"  본문이 이미지뿐 {image_only}건 — 뽑을 글자가 없어 본문 검색에 안 걸림")
    if mb > 2:
        print(f"  ※ 2MB 초과. serve.py 가 gzip({gz:.1f}MB)으로 전송하므로 실사용은 문제없음.")
        print(f"     더 줄이려면 profile.yaml 의 output.preview_chars 를 낮추세요.")
    conn.close()


if __name__ == "__main__":
    build()
