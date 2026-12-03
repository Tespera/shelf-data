# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==13.0.0"]
# ///
"""抓取豆瓣的书影记录（看过、在看；读过、在读、想读），写入 data.json 和 covers/。

用法：
    uv run scripts/fetch.py            # 增量更新
    uv run scripts/fetch.py --probe    # 额外试下载一张封面，确认当前网络可用

走移动端接口 m.douban.com/rexxar（必须带 Referer）。封面有防盗链，必须转存。
任何一类豆瓣列表抓取失败，或条目数异常减少，都保留旧数据并以非零状态退出。

只收录豆瓣上非私密的标记：在豆瓣把某条设为私密，下次同步就会从数据里移除。
"""
import argparse
import colorsys
import io
import json
import os
import re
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
# 豆瓣接口里的状态：done 看过/读过，doing 在看/在读，mark 想看/想读。书架要分三层，书多抓一个“想读”
STATUSES = {"movie": ("done", "doing"), "book": ("done", "doing", "mark")}
# 写进 data.json 时把 mark 叫作 wish，和页面上的“想读”对应
STATUS_NAME = {"mark": "wish"}
BJ = timezone(timedelta(hours=8))


class FetchError(RuntimeError):
    pass


def get(url: str, tries: int = 4, timeout: int = 30) -> bytes:
    last = ""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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
        "status": STATUS_NAME.get(status, status),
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


DESC = "https://www.douban.com/doubanapp//h5/book/{}/desc"
NLC = "http://opac.nlc.cn/F/?func=find-b&find_code=ISB&request={}&local_base=NLC01"
DETAIL = ("isbn", "pages", "height_cm", "binding")
# 国家图书馆的检索服务经常直接断开连接（实测一半以上），每本每次同步只试一次、限时 15 秒，
# 一次同步最多查这么多本，查不到的下次再试，免得拖垮整个同步
NLC_PER_RUN = 10


def plain(html: bytes) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>", "", html.decode("utf-8", "ignore"), flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>|&nbsp;", " ", text))


def parse_nlc(text: str) -> dict:
    """国家图书馆书目的载体形态项，如“362页 ; 21cm”“16,330页 : 照片 ; 21cm”“3册(412;420;419页) ; 22cm”"""
    m = re.search(r"载体形态项 (.*?)cm", text)
    if not m:
        return {}
    form, out = m.group(1), {}
    height = re.search(r"(\d+(?:\.\d+)?)(?:\s*[×x]\s*\d+(?:\.\d+)?)?\s*$", form)
    if height:
        out["height_cm"] = float(height.group(1))
    vols = re.search(r"\d+册\(([\d;]+)页\)", form)
    if vols:
        out["pages"] = [int(p) for p in vols.group(1).split(";")]
    else:
        # “16,330页”：前面是罗马数字页码的前言，一并算进厚度
        pages = re.search(r"([\d,]+)页", form)
        if pages:
            out["pages"] = [sum(int(p) for p in pages.group(1).split(",") if p)]
    if re.search(r"ISBN: [\d-]+ 精装", text):
        out["binding"] = "精装"
    return out


def book_detail(item: dict, previous: dict, budget: list[int]) -> None:
    """书架按真实尺寸摆书用：书号、每册页数、高度（厘米）、精装或平装。
    豆瓣给书号、页数、装帧；国家图书馆书目给高度和分册页数，以它为准。
    查到高度后不再请求；查不到的下次同步再试，页面上缺的尺寸用常见值代替。"""
    item.update({k: previous[k] for k in DETAIL if k in previous})
    if item.get("height_cm"):
        return
    if not item.get("isbn"):   # 豆瓣部分拿到过就不再请求，只补查国家图书馆
        try:
            text = plain(get(DESC.format(item["id"])))
            isbn = re.search(r"ISBN (\d{10,13})", text)
            pages = re.search(r"页数 (\d+)", text)
            binding = re.search(r"装帧 (\S+)", text)
            if isbn:
                item["isbn"] = isbn.group(1)
            if pages and not item.get("pages"):
                item["pages"] = [int(pages.group(1))]
            if binding:
                item["binding"] = "精装" if "精装" in binding.group(1) else "平装"
        except FetchError as e:
            print(f"  豆瓣出版信息失败，下次再试：{item['title']}（{e}）", file=sys.stderr)
    if item.get("isbn") and budget[0] > 0:
        budget[0] -= 1
        try:
            found = parse_nlc(plain(get(NLC.format(item["isbn"]), tries=1, timeout=15)))
        except FetchError as e:
            found = {}
            print(f"  国家图书馆书目失败，下次再试：{item['title']}（{e}）", file=sys.stderr)
        if found.get("binding") or item.get("binding") == "精装":
            found["binding"] = "精装"
        item.update(found)
    time.sleep(DELAY)


def spine_color(path: Path) -> tuple[str, str]:
    """从封面取一个有分量的颜色做书脊（页面上的书架用），并给出配套的字色。"""
    with Image.open(path) as src:
        im = src.convert("RGB").resize((32, 48)).quantize(colors=6)
    pal = im.getpalette()

    def score(entry):
        count, idx = entry
        r, g, b = (v / 255 for v in pal[idx * 3:idx * 3 + 3])
        _, light, sat = colorsys.rgb_to_hls(r, g, b)
        return count * (0.25 + sat) * (0.35 if light > 0.88 or light < 0.06 else 1)

    _, idx = max(im.getcolors(), key=score)
    r, g, b = pal[idx * 3:idx * 3 + 3]
    lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255
    return f"#{r:02x}{g:02x}{b:02x}", "#1d1d1f" if lum > 0.55 else "#faf8f3"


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
        for kind, statuses in STATUSES.items():
            for status in statuses:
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

    # 微信读书已停用（书架只用豆瓣，方便在豆瓣里控制哪些公开），旧数据里的微信读书条目不再保留
    previous_douban = [i for i in old["items"] if i.get("source") != "weread"]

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
    nlc_budget = [NLC_PER_RUN]
    for item in items:
        save_cover(item, known.get((item["kind"] == "book", item["id"]), {}))
        # 书架上的书脊颜色：从封面取色，没有封面时用中性灰
        if item["kind"] == "book":
            item["spine"], item["ink"] = spine_color(ROOT / item["cover"]) if item["cover"] else ("#3a3a3c", "#faf8f3")
            book_detail(item, known.get((True, item["id"]), {}), nlc_budget)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
