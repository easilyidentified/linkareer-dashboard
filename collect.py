"""링커리어 공고 수집기.

모드:
  python collect.py --full [--type N] [--lists-only]   최초 전량 수집
  python collect.py --watch                            신규 감지 (워터마크)
  python collect.py --sweep                            누락 복구 (id 집합 비교)
  python collect.py --refresh                          마감 처리 + 메타 갱신
"""

import argparse
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

# Windows 기본 stdout 인코딩은 cp949 라, 한글이나 '—' 를 파이프·파일로 내보내는
# 순간 UnicodeEncodeError 로 죽는다. 콘솔에서는 멀쩡해 보이다가 스케줄러에서 터진다.
if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

API = "https://api.linkareer.com/graphql"
HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://linkareer.com",
    "Referer": "https://linkareer.com/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}

DB = "linkareer.db"
CRAWL_DELAY = 1.0
KST = timezone(timedelta(hours=9))

# 수집 대상. 인턴 지원만 보므로 5번 하나만 둔다.
# 다른 분야를 다시 보고 싶으면 여기에 줄을 추가하고 collect.py --full 을 돌려라.
#   1 대외활동 / 2 동아리 / 3 공모전 / 5 인턴·채용 / 6 교육
# 주의: 흔히 도는 매핑표(3=인턴, 5=교육)는 틀렸다. 인턴은 5번이다.
# (2026-08-14 각 타입 200건 제목 표본으로 실측 검증)
TYPES = {
    5: "인턴·채용",
}
DETAIL_PRIORITY = [5]

LIST_QUERY = """
query($f: ActivityFilter, $o: ActivityOrder, $p: Pagination) {
  activities(filterBy: $f, orderBy: $o, pagination: $p) {
    totalCount
    nodes {
      id title organizationName createdAt
      recruitStartAt recruitCloseAt
      viewCount scrapCount replyCount
      activityTypeID recruitType group
      organizationType industries{id}
    }
  }
}
"""

# 업종 분류에 쓰는 두 가지. 둘 다 목록 쿼리에 얹히므로 요청이 늘지 않는다.
#   organizationType — 대기업/스타트업/금융권/공공기관 등 11종 (문자열)
#   industries       — 소분류 태그. ref_industries 로 대분류 10종에 매핑한다.
INDUSTRY_TREE_QUERY = "{ rootIndustries{id name children{id name children{id name}}} }"

DETAIL_QUERY = """
query($id: ID!) {
  activity(id: $id) {
    id title organizationName
    recruitStartAt recruitCloseAt
    viewCount scrapCount
    activityTypeID homepageURL
    detailText { id text }
  }
}
"""

REF_TABLES = {
    "ref_categories": "categories",
    "ref_regions": "regions",
    "ref_targets": "activityTargets",
    "ref_onofflines": "onofflines",
}

session = requests.Session()
session.headers.update(HEADERS)


def log(msg):
    print(f"[{datetime.now(KST):%H:%M:%S}] {msg}", flush=True)


# 링커리어는 시간당 약 450건까지만 받고 그 뒤로는 HTTP 429 로 거절한다.
# 한 번 걸리면 한 시간쯤 풀리지 않으므로 재시도하지 않고 이번 실행의 요청을 멈춘다.
rate_limited = False


def gql(query, variables=None):
    """GraphQL 요청. 실패 시 지수 백오프 3회, 그래도 실패하면 None."""
    global rate_limited
    if rate_limited:
        return None
    payload = {"query": query, "variables": variables or {}}
    for attempt in range(3):
        try:
            r = session.post(API, json=payload, timeout=30)
            if r.status_code == 429:
                rate_limited = True
                log("  ! 요청 한도 초과(HTTP 429) — 이번 실행은 여기까지. 다음 실행에서 이어받는다")
                return None
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            body = r.json()
            if body.get("errors"):
                # GraphQL 오류는 서버가 질문을 이해하고 거절한 것이다(숨김 공고 등).
                # 다시 물어도 답이 같으므로 재시도하지 않는다.
                log(f"  · 건너뜀: {body['errors'][0].get('message', '')[:60]}")
                return None
            return body.get("data")
        except Exception as e:  # noqa: BLE001 - 한 건 실패로 전체를 멈추지 않는다
            wait = 2 ** (attempt + 1)
            log(f"  ! 요청 실패({attempt + 1}/3): {e} — {wait}초 후 재시도")
            time.sleep(wait)
    log("  !! 3회 실패, 이 요청은 건너뜀")
    return None


def ms_to_date(ms):
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, KST).strftime("%Y-%m-%d")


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


# ─────────────────────────────── DB ───────────────────────────────


def connect():
    # 상세 수집이 백그라운드로 도는 동안 build.py가 읽을 수 있도록 WAL 사용.
    # timeout 은 락 대기 한계다. 짧으면 모드끼리 겹칠 때 한쪽이 죽는다.
    conn = sqlite3.connect(DB, timeout=120)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS activities (
            id                INTEGER PRIMARY KEY,
            title             TEXT,
            organization_name TEXT,
            activity_type_id  INTEGER,
            type_name         TEXT,
            created_at        INTEGER,
            recruit_start_at  INTEGER,
            recruit_close_at  INTEGER,
            start_date        TEXT,
            close_date        TEXT,
            view_count        INTEGER,
            scrap_count       INTEGER,
            reply_count       INTEGER,
            homepage_url      TEXT,
            detail_text       TEXT,
            url               TEXT,
            organization_type TEXT,
            industry_ids      TEXT,
            first_seen_at     INTEGER,
            last_updated_at   INTEGER,
            is_open           INTEGER DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_type_created
            ON activities(activity_type_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_open ON activities(is_open);

        CREATE TABLE IF NOT EXISTS snapshots (
            activity_id INTEGER,
            captured_at INTEGER,
            view_count  INTEGER,
            scrap_count INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_snap ON snapshots(activity_id, captured_at);

        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

        CREATE TABLE IF NOT EXISTS ref_categories  (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE IF NOT EXISTS ref_regions     (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE IF NOT EXISTS ref_targets     (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE IF NOT EXISTS ref_onofflines  (id INTEGER PRIMARY KEY, name TEXT);
        -- 소분류 업종 id → 대분류 이름
        CREATE TABLE IF NOT EXISTS ref_industries
            (id INTEGER PRIMARY KEY, name TEXT, root TEXT);
        """
    )
    # 기존 DB 에 나중에 추가된 열을 채운다
    have = {r["name"] for r in conn.execute("PRAGMA table_info(activities)")}
    for col in ("organization_type", "industry_ids"):
        if col not in have:
            conn.execute(f"ALTER TABLE activities ADD COLUMN {col} TEXT")
    conn.commit()


def meta_get(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def load_refs(conn):
    """참조 테이블 최초 1회 적재."""
    for table, field in REF_TABLES.items():
        have = conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
        if have:
            continue
        data = gql("{ %s{id name} }" % field)
        time.sleep(CRAWL_DELAY)
        if not data or not data.get(field):
            log(f"  참조 {field} 적재 실패 — 건너뜀")
            continue
        conn.executemany(
            f"INSERT OR REPLACE INTO {table}(id,name) VALUES(?,?)",
            [(int(x["id"]), x["name"]) for x in data[field]],
        )
        conn.commit()
        log(f"  참조 {field}: {len(data[field])}건 적재")
    load_industry_tree(conn)


def load_industry_tree(conn):
    """업종 3단 트리를 받아 소분류 → 대분류 매핑으로 펼쳐 저장한다."""
    if conn.execute("SELECT COUNT(*) c FROM ref_industries").fetchone()["c"]:
        return
    data = gql(INDUSTRY_TREE_QUERY)
    time.sleep(CRAWL_DELAY)
    if not data or not data.get("rootIndustries"):
        log("  참조 rootIndustries 적재 실패 — 업종은 '미상'으로 남는다")
        return
    rows = []
    for root in data["rootIndustries"]:
        for c2 in root.get("children") or []:
            rows.append((int(c2["id"]), c2["name"], root["name"]))
            for c3 in c2.get("children") or []:
                rows.append((int(c3["id"]), c3["name"], root["name"]))
    conn.executemany(
        "INSERT OR REPLACE INTO ref_industries(id,name,root) VALUES(?,?,?)", rows)
    conn.commit()
    log(f"  참조 rootIndustries: 소분류 {len(rows)}건 → 대분류 "
        f"{len(data['rootIndustries'])}종 매핑")


def now_ms():
    return int(time.time() * 1000)


def upsert_list_node(conn, n):
    """목록 응답 1건을 저장. 기존 건이면 카운터만 갱신하고 snapshot 기록."""
    aid = int(n["id"])
    ts = now_ms()
    tid = n.get("activityTypeID")
    otype = n.get("organizationType") or None
    inds = ",".join(str(i["id"]) for i in (n.get("industries") or [])) or None
    exists = conn.execute("SELECT 1 FROM activities WHERE id=?", (aid,)).fetchone()

    if exists:
        conn.execute(
            "UPDATE activities SET title=?, organization_name=?, "
            "recruit_start_at=?, recruit_close_at=?, start_date=?, close_date=?, "
            "view_count=?, scrap_count=?, reply_count=?, "
            "organization_type=?, industry_ids=?, last_updated_at=?, is_open=1 "
            "WHERE id=?",
            (
                n["title"], n["organizationName"],
                n.get("recruitStartAt"), n.get("recruitCloseAt"),
                ms_to_date(n.get("recruitStartAt")), ms_to_date(n.get("recruitCloseAt")),
                n.get("viewCount"), n.get("scrapCount"), n.get("replyCount"),
                otype, inds, ts, aid,
            ),
        )
    else:
        conn.execute(
            "INSERT INTO activities (id,title,organization_name,activity_type_id,"
            "type_name,created_at,recruit_start_at,recruit_close_at,start_date,close_date,"
            "view_count,scrap_count,reply_count,organization_type,industry_ids,"
            "url,first_seen_at,last_updated_at,is_open) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                aid, n["title"], n["organizationName"], tid,
                TYPES.get(tid, str(tid)), n.get("createdAt"),
                n.get("recruitStartAt"), n.get("recruitCloseAt"),
                ms_to_date(n.get("recruitStartAt")), ms_to_date(n.get("recruitCloseAt")),
                n.get("viewCount"), n.get("scrapCount"), n.get("replyCount"),
                otype, inds,
                f"https://linkareer.com/activity/{aid}", ts, ts,
            ),
        )

    conn.execute(
        "INSERT INTO snapshots(activity_id,captured_at,view_count,scrap_count) "
        "VALUES(?,?,?,?)",
        (aid, ts, n.get("viewCount"), n.get("scrapCount")),
    )
    return not exists


def fetch_page(type_id, page, page_size=100):
    data = gql(
        LIST_QUERY,
        {
            "f": {"activityTypeIDs": [str(type_id)], "status": "OPEN"},
            "o": {"field": "CREATED_AT", "direction": "DESC"},
            "p": {"page": page, "pageSize": page_size},
        },
    )
    time.sleep(CRAWL_DELAY)
    if not data or not data.get("activities"):
        return None, 0
    a = data["activities"]
    return a["nodes"], a["totalCount"]


def fetch_detail(aid):
    data = gql(DETAIL_QUERY, {"id": str(aid)})
    time.sleep(CRAWL_DELAY)
    if not data:
        return None
    return data.get("activity")


def save_detail(conn, a):
    text = (a.get("detailText") or {}).get("text") or ""
    conn.execute(
        "UPDATE activities SET homepage_url=?, detail_text=?, last_updated_at=? WHERE id=?",
        (a.get("homepageURL"), text, now_ms(), int(a["id"])),
    )


# ────────────────────────────── 모드 ──────────────────────────────


def collect_lists(conn, type_ids, page_size=100):
    """지정 타입의 목록을 끝까지 페이지네이션하며 적재. 본 id 집합을 반환."""
    seen, new_total = set(), 0
    for tid in type_ids:
        page, total, added = 1, None, 0
        while True:
            nodes, tc = fetch_page(tid, page, page_size)
            if nodes is None:
                log(f"  [{TYPES[tid]}] {page}p 실패 — 이 타입 중단")
                break
            if total is None:
                total = tc
            for n in nodes:
                seen.add(int(n["id"]))
                if upsert_list_node(conn, n):
                    added += 1
            conn.commit()
            log(f"  [{TYPES[tid]}] {page}p  누적 {min(page * page_size, total)}/{total}  신규 {added}")
            if len(nodes) < page_size or page * page_size >= total:
                break
            page += 1
        new_total += added
        # 워터마크 갱신
        row = conn.execute(
            "SELECT MAX(created_at) m FROM activities WHERE activity_type_id=?", (tid,)
        ).fetchone()
        if row and row["m"]:
            meta_set(conn, f"watermark_{tid}", row["m"])
        conn.commit()
    return seen, new_total


def fill_details(conn, limit=None):
    """detail_text가 비어 있는 건을 우선순위 순으로 채운다. 중단 후 재실행하면 이어서 진행."""
    order = " ".join(
        f"WHEN {t} THEN {i}" for i, t in enumerate(DETAIL_PRIORITY)
    )
    sql = (
        "SELECT id, activity_type_id FROM activities "
        "WHERE is_open=1 AND (detail_text IS NULL OR detail_text='') "
        f"ORDER BY CASE activity_type_id {order} ELSE 99 END, created_at DESC"
    )
    if limit:
        sql += f" LIMIT {limit}"
    rows = conn.execute(sql).fetchall()
    if not rows:
        log("  상세 미수집 건 없음")
        return 0

    est = len(rows) * CRAWL_DELAY / 60
    log(f"  상세 수집 대상 {len(rows)}건 (예상 {est:.0f}분)")
    done = 0
    for i, row in enumerate(rows, 1):
        if rate_limited:
            break
        a = fetch_detail(row["id"])
        if a:
            save_detail(conn, a)
            done += 1
        # 5건마다 커밋 — 쓰기 락을 오래 잡으면 동시에 도는 --watch 가 대기하게 된다
        if i % 5 == 0 or i == len(rows):
            conn.commit()
        if i % 25 == 0 or i == len(rows):
            log(f"  상세 {i}/{len(rows)}  ({TYPES.get(row['activity_type_id'], '?')})")
    conn.commit()
    return done


def mode_full(conn, only_type=None, lists_only=False):
    type_ids = [only_type] if only_type else list(TYPES)
    log(f"=== --full: {', '.join(TYPES[t] for t in type_ids)} ===")
    _, added = collect_lists(conn, type_ids)
    log(f"목록 완료 — 신규 {added}건")
    if lists_only:
        log("(--lists-only: 상세 수집 건너뜀)")
        return
    fill_details(conn)
    log("=== --full 완료 ===")


def mode_watch(conn):
    """워터마크 방식 증분 감지. 정상 운영 시 타입당 요청 1회."""
    log("=== --watch ===")
    PAGE_SIZE, MAX_PAGES = 100, 10
    new_ids = []

    for tid in TYPES:
        wm = meta_get(conn, f"watermark_{tid}")
        wm = int(wm) if wm else 0
        page, stop = 1, False
        while page <= MAX_PAGES and not stop:
            nodes, _ = fetch_page(tid, page, PAGE_SIZE)
            if not nodes:
                break
            for n in nodes:
                if upsert_list_node(conn, n):
                    new_ids.append(int(n["id"]))
            conn.commit()
            oldest = min((n.get("createdAt") or 0) for n in nodes)
            if oldest <= wm or len(nodes) < PAGE_SIZE:
                stop = True
            else:
                page += 1
        if not stop and page > MAX_PAGES:
            log(f"  ! [{TYPES[tid]}] {MAX_PAGES}페이지 초과 — 장기 공백 감지. "
                "collect.py --full 권장")
        row = conn.execute(
            "SELECT MAX(created_at) m FROM activities WHERE activity_type_id=?", (tid,)
        ).fetchone()
        if row and row["m"]:
            meta_set(conn, f"watermark_{tid}", row["m"])
        conn.commit()

    if new_ids:
        log(f"신규 {len(new_ids)}건 — 상세 수집")
        for aid in new_ids:
            a = fetch_detail(aid)
            if a:
                save_detail(conn, a)
                # 반드시 건별로 커밋한다. 여기서 모아 커밋하면 네트워크 대기까지
                # 쓰기 트랜잭션에 묶여, 동시에 도는 --sweep 을 락 타임아웃으로 죽인다.
                conn.commit()
        for aid in new_ids:
            r = conn.execute(
                "SELECT title, organization_name, type_name FROM activities WHERE id=?",
                (aid,),
            ).fetchone()
            if r:
                print(f"NEW: {r['title']} ({r['organization_name']}) [{r['type_name']}]")
    else:
        log("신규 없음")
    log("=== --watch 완료 ===")


def mode_sweep(conn):
    """정렬과 무관하게 id 집합 전체를 비교해 누락(특히 PENDING→OPEN 전환분)을 복구."""
    log("=== --sweep ===")
    seen, added = collect_lists(conn, list(TYPES))
    log(f"목록 {len(seen)}건 확인, 신규 {added}건")
    # 3시간마다 도는 안전망이므로 상세 보강은 회당 300건(약 5분)으로 묶는다.
    # 최초 설치 직후처럼 미수집이 많아도 몇 번의 sweep 으로 따라잡는다.
    filled = fill_details(conn, limit=300)
    log(f"상세 {filled}건 보강 — === --sweep 완료 ===")


def mode_refresh(conn):
    """OPEN 목록에 없는 건을 마감 처리하고 메타데이터를 갱신."""
    log("=== --refresh ===")
    seen, added = collect_lists(conn, list(TYPES))
    if not seen or rate_limited:
        log("목록 수집 실패 — 마감 처리를 건너뜀(오판 방지)")
        return
    known = {
        r["id"] for r in conn.execute("SELECT id FROM activities WHERE is_open=1")
    }
    closed = known - seen
    if closed:
        conn.executemany(
            "UPDATE activities SET is_open=0, last_updated_at=? WHERE id=?",
            [(now_ms(), i) for i in closed],
        )
        conn.commit()
    log(f"신규 {added}건 / 마감 처리 {len(closed)}건")
    fill_details(conn)
    log("=== --refresh 완료 ===")


def main():
    p = argparse.ArgumentParser(description="링커리어 공고 수집기")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--full", action="store_true", help="전량 수집")
    g.add_argument("--watch", action="store_true", help="신규 감지 (워터마크)")
    g.add_argument("--sweep", action="store_true", help="누락 복구")
    g.add_argument("--refresh", action="store_true", help="마감 처리 + 메타 갱신")
    p.add_argument("--type", type=int, choices=list(TYPES), help="--full 대상 타입 한정")
    p.add_argument("--lists-only", action="store_true", help="--full 시 상세 수집 생략")
    args = p.parse_args()

    conn = connect()
    init_db(conn)
    load_refs(conn)  # 이미 채워져 있으면 즉시 반환한다
    started = time.time()
    try:
        if args.full:
            mode_full(conn, args.type, args.lists_only)
        elif args.watch:
            mode_watch(conn)
        elif args.sweep:
            mode_sweep(conn)
        elif args.refresh:
            mode_refresh(conn)
    except KeyboardInterrupt:
        conn.commit()
        log("중단됨 — 여기까지 저장. 재실행하면 이어서 진행합니다.")
        sys.exit(130)
    finally:
        conn.commit()
        conn.close()
    log(f"총 소요 {time.time() - started:.0f}초")


if __name__ == "__main__":
    main()
