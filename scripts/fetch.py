# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==13.0.0"]
# ///
"""抓取豆瓣的书影记录和微信读书的书架，写入 data.json 和 covers/。

用法：
    uv run scripts/fetch.py            # 增量更新
    uv run scripts/fetch.py --probe    # 额外试下载一张封面，确认当前网络可用

走移动端接口 m.douban.com/rexxar（必须带 Referer）。封面有防盗链，必须转存。
任何一类豆瓣列表抓取失败，或条目数异常减少，都保留旧数据并以非零状态退出。

微信读书走官方 Agent 接口，需要环境变量 WEREAD_API_KEY；只收录非私密的书。
没设该变量时沿用上次的微信读书条目；接口出错时同样沿用，但以非零状态退出。
"""
import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image

USER_ID = "162368243"
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data.json"
HEARTBEAT = ROOT / "heartbeat.json"
COVERS = ROOT / "covers"
API = f"https://m.douban.com/rexxar/api/v2/user/{USER_ID}/interests"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148")
REFERER = f"https://m.douban.com/people/{USER_ID}/"
PAGE = 50
DELAY = 1.5
KINDS = ("movie", "book")
STATUSES = ("done", "doing")
BJ = timezone(timedelta(hours=8))
WEREAD_API = "https://i.weread.qq.com/api/agent/gateway"
WEREAD_SKILL_VERSION = "1.0.6"


class FetchError(RuntimeError):
    pass


def get(url: str, tries: int = 4) -> bytes:
    last = ""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
        except OSError as e:
            last = str(e)
        time.sleep(DELAY * (i + 2))
    raise FetchError(f"{last}: {url}")


def fetch_list(kind: str, status: str) -> list[dict]:
    out: list[dict] = []
    start = 0
    while True:
        url = f"{API}?type={kind}&status={status}&start={start}&count={PAGE}&for_mobile=1"
        try:
            data = json.loads(get(url))
        except ValueError as e:
            raise FetchError(f"返回的不是 JSON: {url}") from e
        if "interests" not in data:
            raise FetchError(f"接口返回异常 {data.get('code')} {data.get('msg')}: {url}")
        out += data["interests"]
        start += PAGE
        time.sleep(DELAY)
        if start >= int(data.get("total") or 0):
            return out


def to_item(kind: str, status: str, raw: dict) -> dict:
    subject = raw.get("subject") or {}
    sid = str(subject.get("id") or "")
    year = str(subject.get("year") or "")
    pic = subject.get("pic") or {}
    return {
        "id": sid,
        "source": "douban",
        "kind": "book" if kind == "book" else ("tv" if subject.get("subtype") == "tv" else "movie"),
        "status": status,
        "title": subject.get("title") or "",
        "year": int(year) if year.isdigit() else None,
        "meta": subject.get("card_subtitle") or "",
        "genres": subject.get("genres") or [],
        "marked_at": (raw.get("create_time") or "")[:10],
        "my_rating": int((raw.get("rating") or {}).get("value") or 0),
        "my_comment": raw.get("comment") or "",
        "my_tags": raw.get("tags") or [],
        "douban_rating": (subject.get("rating") or {}).get("value") or None,
        "url": subject.get("url") or "",
        "_pic": pic.get("large") or pic.get("normal") or subject.get("cover_url") or "",
    }


def weread_call(key: str, api: str, **params) -> dict:
    body = json.dumps({"api_name": api, "skill_version": WEREAD_SKILL_VERSION, **params}).encode()
    req = urllib.request.Request(WEREAD_API, data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
    except (OSError, ValueError) as e:
        raise FetchError(f"微信读书 {api}: {e}") from e
    if data.get("errcode"):
        raise FetchError(f"微信读书 {api}: {data.get('errcode')} {data.get('errmsg')}")
    return data


def fetch_weread(key: str) -> list[dict]:
    """书架上的非私密书。读完为 done，读过一部分为 doing，没翻开为 shelf。"""
    shelf = weread_call(key, "/shelf/sync")
    if "books" not in shelf:
        raise FetchError("微信读书书架返回缺少 books 字段")
    items = []
    for book in shelf["books"]:
        # 缺少 secret 字段时按私密处理
        if book.get("secret") != 0:
            continue
        book_id = str(book["bookId"])
        if book.get("finishReading"):
            status = "done"
        else:
            progress = weread_call(key, "/book/getprogress", bookId=book_id).get("book") or {}
            status = "doing" if progress.get("progress") or progress.get("isStartReading") else "shelf"
            time.sleep(DELAY / 3)
        read_at = book.get("readUpdateTime")
        items.append({
            "id": f"wr-{book_id}",
            "source": "weread",
            "kind": "book",
            "status": status,
            "title": book.get("title") or "",
            "year": None,
            "meta": book.get("author") or "",
            "genres": [book["category"]] if book.get("category") else [],
            "marked_at": datetime.fromtimestamp(read_at, BJ).date().isoformat() if read_at else "",
            "my_rating": 0,
            "my_comment": "",
            "my_tags": [],
            "douban_rating": None,
            "url": book.get("deepLink") or "",
            "_pic": (book.get("cover") or "").replace("/t6_", "/t9_"),
        })
    return items


def to_cover(url: str) -> tuple[bytes, int, int]:
    """下载封面，保持原尺寸转成 webp。"""
    im = Image.open(io.BytesIO(get(url))).convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=85, method=6)
    return buf.getvalue(), im.width, im.height


def save_cover(item: dict, previous: dict) -> None:
    url = item.pop("_pic")
    name = f"{'book' if item['kind'] == 'book' else 'movie'}-{item['id']}.webp"
    path = COVERS / name
    if path.exists():
        if previous.get("cover"):
            item.update({k: previous[k] for k in ("cover", "cover_w", "cover_h")})
            return
        with Image.open(path) as im:
            item.update(cover=f"covers/{name}", cover_w=im.width, cover_h=im.height)
        return
    item.update(cover=None, cover_w=None, cover_h=None)
    if not url:
        return
    try:
        body, width, height = to_cover(url)
    except (FetchError, OSError) as e:
        print(f"  封面失败，下次再试：{item['title']}（{e}）", file=sys.stderr)
        return
    path.write_bytes(body)
    item.update(cover=f"covers/{name}", cover_w=width, cover_h=height)
    time.sleep(DELAY / 3)


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    args = ap.parse_args()

    old = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {"items": []}
    known = {(i["kind"] == "book", i["id"]): i for i in old["items"]}

    raw: list[tuple[str, str, dict]] = []
    try:
        for kind in KINDS:
            for status in STATUSES:
                rows = fetch_list(kind, status)
                print(f"{kind}/{status}: {len(rows)}")
                raw += [(kind, status, r) for r in rows]
        if args.probe:
            url = next(to_item(k, s, r)["_pic"] for k, s, r in raw)
            _, w, h = to_cover(url)
            print(f"封面下载正常：{w}x{h}")
    except FetchError as e:
        print(f"抓取失败，保留旧数据：{e}", file=sys.stderr)
        return 1

    previous_weread = [i for i in old["items"] if i.get("source") == "weread"]
    previous_douban = [i for i in old["items"] if i.get("source") != "weread"]
    weread_error = ""
    weread_items = None
    key = os.environ.get("WEREAD_API_KEY", "").strip()
    if key:
        try:
            weread_items = fetch_weread(key)
            print(f"weread（非私密）: {len(weread_items)}")
        except FetchError as e:
            weread_error = str(e)

    items, seen = [], set()
    for kind, status, row in raw:
        if row.get("is_private"):
            continue
        item = to_item(kind, status, row)
        dedup = (kind == "book", item["id"])
        if item["id"] and dedup not in seen:
            seen.add(dedup)
            items.append(item)

    # 接口改版或被限制时可能返回空列表，不能用它覆盖已有记录
    if previous_douban and len(items) < len(previous_douban) * 0.9:
        print(f"豆瓣条目从 {len(previous_douban)} 变为 {len(items)}，疑似异常，保留旧数据。"
              "确认是你自己删的标记后，删除 data.json 重跑。", file=sys.stderr)
        return 1

    COVERS.mkdir(exist_ok=True)
    for item in items + (weread_items or []):
        save_cover(item, known.get((item["kind"] == "book", item["id"]), {}))
    items += previous_weread if weread_items is None else weread_items
    items.sort(key=lambda i: (i["marked_at"], i["id"]), reverse=True)

    used = {Path(i["cover"]).name for i in items if i["cover"]}
    for path in COVERS.glob("*.webp"):
        if path.name not in used:
            path.unlink()

    now = datetime.now(BJ)
    if items != old["items"]:
        write_json(DATA, {"updated_at": now.isoformat(timespec="seconds"),
                          "source": f"https://www.douban.com/people/{USER_ID}/",
                          "items": items})
        print(f"已更新：{len(items)} 条")
    else:
        print("没有变化")
    # 公开仓库连续 60 天没有提交，GitHub 会停掉定时任务；每月记一次心跳
    month = {"month": now.strftime("%Y-%m")}
    if not HEARTBEAT.exists() or json.loads(HEARTBEAT.read_text()) != month:
        write_json(HEARTBEAT, month)
    print(f"缺封面：{sum(1 for i in items if not i['cover'])}")
    if weread_error:
        print(f"微信读书抓取失败，沿用旧数据：{weread_error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
