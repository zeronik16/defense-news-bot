#!/usr/bin/env python3
"""
국방 뉴스 → 텔레그램 알림 봇

keywords.txt 의 키워드로 구글 뉴스 RSS를 확인하고,
처음 보는 기사만 텔레그램으로 보냅니다.
보낸 기사는 seen.json 에 기록해 중복 전송을 막습니다.

환경변수
  TELEGRAM_BOT_TOKEN   (필수) BotFather 에게 받은 토큰
  TELEGRAM_CHAT_ID     (필수) 메시지를 받을 채팅 ID
  TITLE_MATCH_ONLY     제목에 키워드가 있는 기사만 보냄 (기본 true)
  MAX_AGE_HOURS        이 시간보다 오래된 기사는 무시 (기본 12)
  MAX_PER_RUN          한 번 실행에 보낼 최대 기사 수 (기본 15)
  SIM_THRESHOLD        제목이 이만큼 비슷하면 같은 사건으로 묶음 (0~1, 기본 0.7)
  OLD_YEAR_FILTER      제목에 2년 이상 지난 연도만 있으면 옛날 기사로 보고 건너뜀 (기본 true)

실행 옵션
  --test     텔레그램 연결 확인용 테스트 메시지만 보냄
  --dry-run  보내지 않고 화면에 출력만 함 (seen.json 도 바꾸지 않음)
  --merge-seen 파일  다른 실행이 저장한 seen.json 과 합침 (워크플로 저장 단계용)
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

BASE = os.path.dirname(os.path.abspath(__file__))
KEYWORDS_FILE = os.path.join(BASE, "keywords.txt")
SEEN_FILE = os.path.join(BASE, "seen.json")

KST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (compatible; defense-news-bot/1.0)"
KEEP_DAYS = 3  # seen.json 에 기록을 보관하는 기간


def env_bool(name, default):
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")


TITLE_MATCH_ONLY = env_bool("TITLE_MATCH_ONLY", True)
MAX_AGE_HOURS = float(os.getenv("MAX_AGE_HOURS") or 12)
MAX_PER_RUN = int(os.getenv("MAX_PER_RUN") or 15)
SIM_THRESHOLD = float(os.getenv("SIM_THRESHOLD") or 0.7)
RECENT_HOURS = 24  # 이 시간 안에 보낸 기사와 비슷하면 다시 보내지 않음
OLD_YEAR_FILTER = env_bool("OLD_YEAR_FILTER", True)


# ---------------------------------------------------------------- 키워드
def load_keywords(path=KEYWORDS_FILE):
    """한 줄에 하나. '#' 주석, '-단어' 제외 키워드, '-@언론사' 그 언론사 기사 제외."""
    include, exclude, bad_sources = [], [], []
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("-@"):
                w = s[2:].strip()
                if w:
                    bad_sources.append(w)
            elif s.startswith("-"):
                w = s[1:].strip()
                if w:
                    exclude.append(w)
            elif s not in include:
                include.append(s)
    return include, exclude, bad_sources


def is_old_news(title, now_year):
    """제목에 나오는 연도가 모두 2년 이상 지난 해면 옛날 기사로 봄.
    예) 2026년에 '2023년 상반기 신규직원 모집' → 옛날 기사
        '2023년 계약한 K2, 2026년 인도' → 최근 연도가 있으니 통과"""
    years = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})\s*년(?!대)", title)]
    return bool(years) and max(years) <= now_year - 2


def squash(text):
    """비교용: 공백을 없애고 소문자로. '방산수출'과 '방산 수출'을 같게 봄."""
    return re.sub(r"\s+", "", text).lower()


def norm_title(title):
    """중복 판단용: 기호와 공백을 모두 뺀 제목."""
    return re.sub(r"[\W_]+", "", title).lower()


# 같은 사건 판단 때 무시하는 흔한 단어 (어느 기사에나 나와서 구분에 도움이 안 됨)
COMMON_WORDS = ["방위사업청", "방사청", "방산", "국방", "계약", "체결", "양산", "규모",
                "후속", "개최", "포토", "단독", "속보", "종합", "추진", "발표", "관련",
                "사업", "억원", "억", "원"]
COMMON_WORDS.sort(key=len, reverse=True)


def title_features(title):
    s = title.lower()
    s = re.sub(r"(\d)\s*천\s*(\d)", r"\1\2", s)  # 2천524억 → 2524억
    s = re.sub(r"\[[^\]]*\]", "", s)              # [포토], [단독] 같은 머리말 제거
    nums = set(re.findall(r"\d{2,}", s))
    s = re.sub(r"[\W_]+", "", s)
    for w in COMMON_WORDS:
        s = s.replace(w, "")
    return {s[i:i + 2] for i in range(len(s) - 1)}, nums


def similarity(f1, f2):
    """두 제목이 같은 사건을 다룰 가능성 (0~1). 숫자(금액 등)가 같으면 가산, 다르면 감산."""
    (a, na), (b, nb) = f1, f2
    if not a or not b:
        return 0.0
    score = len(a & b) / min(len(a), len(b))
    if na and nb:
        score = score + 0.3 if na & nb else score * 0.5
    return min(score, 1.0)


def group_similar(items, recent_titles):
    """비슷한 제목끼리 묶음. 최근에 이미 보낸 사건과 비슷한 묶음은 따로 돌려줌."""
    recent_feats = [title_features(t) for t in recent_titles]
    groups = []
    for it in items:  # 오래된 기사부터
        f = title_features(it["title"])
        for g in groups:
            if similarity(f, g["feat"]) >= SIM_THRESHOLD:
                g["others"].append(it)
                break
        else:
            groups.append({"main": it, "feat": f, "others": []})
    fresh, already = [], []
    for g in groups:
        dup = any(similarity(g["feat"], rf) >= SIM_THRESHOLD for rf in recent_feats)
        (already if dup else fresh).append(g)
    return fresh, already


# ---------------------------------------------------------------- 뉴스 수집
def feed_url(keyword):
    q = f'"{keyword}"' if " " in keyword else keyword
    q += " when:1d"  # 최근 하루치만
    params = {"q": q, "hl": "ko", "gl": "KR", "ceid": "KR:ko"}
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(params)


def parse_feed(data):
    root = ET.fromstring(data)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or link).strip()
        src = it.find("source")
        source = (src.text or "").strip() if src is not None else ""
        published = None
        pub = it.findtext("pubDate")
        if pub:
            try:
                published = parsedate_to_datetime(pub)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                published = None
        suffix = " - " + source
        if source and title.endswith(suffix):
            title = title[: -len(suffix)].strip()
        if title and link:
            items.append({"title": title, "link": link, "guid": guid,
                          "source": source, "published": published})
    return items


def fetch_feed(keyword, retries=2):
    """구글 뉴스가 가끔 응답하지 않거나 거절하므로 한 번 더 시도함."""
    req = urllib.request.Request(feed_url(keyword), headers={"User-Agent": UA})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return parse_feed(r.read())
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(3)


# ---------------------------------------------------------------- 기록
def load_seen():
    """(ids, recent) 를 돌려줌. 첫 실행이면 None."""
    if not os.path.exists(SEEN_FILE):
        return None
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("ids", {}), data.get("recent", {})
    except (OSError, ValueError):
        return {}, {}


def save_seen(seen, recent):
    now = time.time()
    seen = {k: t for k, t in seen.items() if t >= now - KEEP_DAYS * 86400}
    recent = {k: t for k, t in recent.items() if t >= now - RECENT_HOURS * 3600}
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump({"ids": seen, "recent": recent}, f, ensure_ascii=False, indent=0, sort_keys=True)
        f.write("\n")


def merge_seen(other_path):
    """저장소의 최신 seen.json 에 이번 실행의 기록을 합침 (둘 다 남기고, 시각은 늦은 쪽)."""
    try:
        with open(other_path, encoding="utf-8") as f:
            other = json.load(f)
    except (OSError, ValueError):
        return
    cur = load_seen() or ({}, {})
    merged = []
    for mine, theirs in zip(cur, (other.get("ids", {}), other.get("recent", {}))):
        m = dict(mine)
        for k, t in theirs.items():
            m[k] = max(t, m.get(k, 0))
        merged.append(m)
    save_seen(*merged)


def item_keys(item):
    return ["g:" + item["guid"], "t:" + norm_title(item["title"])]


# ---------------------------------------------------------------- 텔레그램
def tg_send(text, token, chat_id, retries=3):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=20) as r:
                return json.load(r).get("ok", False)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            if e.code == 429:  # 너무 빨리 보냄 → 기다렸다 재시도
                try:
                    wait = json.loads(detail)["parameters"]["retry_after"]
                except (ValueError, KeyError):
                    wait = 5
                time.sleep(wait + 1)
                continue
            print(f"[텔레그램 오류] {e.code}: {detail}", file=sys.stderr)
            return False
        except urllib.error.URLError as e:
            print(f"[텔레그램 연결 오류] {e}", file=sys.stderr)
            time.sleep(2 * (attempt + 1))
    return False


def format_item(item, others=()):
    t = item["published"].astimezone(KST).strftime("%m/%d %H:%M") if item["published"] else ""
    src = item["source"]
    n_more = len({o["source"] for o in others if o["source"] != src}) or len(others)
    if others:
        src = f"{src} 외 {n_more}곳" if src else f"외 {n_more}곳"
    meta = " · ".join(x for x in (src, t) if x)
    return (f"<b>[{html.escape(item['keyword'])}]</b> "
            f"<a href=\"{html.escape(item['link'], quote=True)}\">{html.escape(item['title'])}</a>"
            + (f"\n<i>{html.escape(meta)}</i>" if meta else ""))


# ---------------------------------------------------------------- 메인
def collect(include, exclude, fetch=fetch_feed, bad_sources=()):
    now = datetime.now(timezone.utc)
    max_age = timedelta(hours=MAX_AGE_HOURS)
    excl = [squash(w) for w in exclude]
    bad = [squash(w) for w in bad_sources]
    now_year = datetime.now(KST).year
    found, failures = {}, 0
    for kw in include:
        try:
            items = fetch(kw)
        except Exception as e:  # 한 키워드가 실패해도 나머지는 계속
            failures += 1
            print(f"[수집 실패] {kw}: {e}", file=sys.stderr)
            continue
        k = squash(kw)
        for it in items:
            st = squash(it["title"])
            if TITLE_MATCH_ONLY and k not in st:
                continue
            if any(x in st for x in excl):
                continue
            if bad and any(x == squash(it["source"]) for x in bad):
                continue
            if OLD_YEAR_FILTER and is_old_news(it["title"], now_year):
                continue
            if it["published"] and now - it["published"] > max_age:
                continue
            nt = norm_title(it["title"])
            if nt not in found:
                it["keyword"] = kw
                found[nt] = it
    if include and failures == len(include):
        raise RuntimeError("모든 키워드 수집에 실패했습니다")
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(found.values(), key=lambda x: x["published"] or oldest)


def main(argv):
    if "--merge-seen" in argv:
        merge_seen(argv[argv.index("--merge-seen") + 1])
        return 0
    dry = "--dry-run" in argv
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not dry and not (token and chat_id):
        print("TELEGRAM_BOT_TOKEN 과 TELEGRAM_CHAT_ID 를 설정하세요.", file=sys.stderr)
        return 2

    include, exclude, bad_sources = load_keywords()

    if "--test" in argv:
        ok = tg_send("✅ 국방 뉴스 봇 연결 확인\n키워드: " + html.escape(", ".join(include)),
                     token, chat_id)
        print("테스트 전송 성공" if ok else "테스트 전송 실패")
        return 0 if ok else 1

    if not include:
        print("keywords.txt 에 키워드가 없습니다.", file=sys.stderr)
        return 2

    try:
        items = collect(include, exclude, bad_sources=bad_sources)
    except RuntimeError as e:
        # 구글 뉴스 일시 장애: 실패로 표시하지 않고 다음 실행에 다시 시도 (기록은 그대로)
        print(f"::warning::{e} — 다음 실행에 다시 시도합니다.")
        return 0
    state = load_seen()
    first_run = state is None
    seen, recent = state if state else ({}, {})
    now = time.time()

    new = [it for it in items if not any(k in seen for k in item_keys(it))]
    groups, already = group_similar(new, list(recent))

    def mark(group):
        for it in [group["main"]] + group["others"]:
            for k in item_keys(it):
                seen[k] = now
            recent[it["title"]] = now

    if first_run:
        # 첫 실행에는 지금 있는 기사를 '본 것'으로만 기록하고, 시작 알림만 보냄
        msg = (f"🛰 국방 뉴스 봇 시작\n키워드: {html.escape(', '.join(include))}"
               + (f"\n제외: {html.escape(', '.join(exclude))}" if exclude else "")
               + (f"\n제외 언론사: {html.escape(', '.join(bad_sources))}" if bad_sources else "")
               + f"\n지금부터 새로 올라오는 기사를 알려드릴게요. (현재 {len(groups)}건은 건너뜀)")
        if dry:
            print(msg)
        else:
            tg_send(msg, token, chat_id)
        to_send, skipped = [], groups
    else:
        to_send = groups[-MAX_PER_RUN:]  # 너무 많으면 최신 사건 위주로
        skipped = groups[:-MAX_PER_RUN] if len(groups) > MAX_PER_RUN else []

    for g in to_send:
        text = format_item(g["main"], g["others"])
        if dry:
            print(text, "\n")
        elif not tg_send(text, token, chat_id):
            continue  # 실패한 건 기록하지 않아 다음 실행에 다시 시도
        mark(g)
        time.sleep(1)

    for g in skipped + already:  # 생략했거나 이미 보낸 사건과 같은 기사
        mark(g)
    if skipped and not first_run:
        note = f"… 외 {len(skipped)}건은 생략했어요 (한 번에 최대 {MAX_PER_RUN}건)."
        print(note) if dry else tg_send(note, token, chat_id)

    if not dry:
        save_seen(seen, recent)
    print(f"수집 {len(items)}건 · 새 기사 {len(new)}건 · 새 사건 {len(groups)}건 · "
          f"이미 보낸 사건 {len(already)}건 · 전송 {len(to_send)}건")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
