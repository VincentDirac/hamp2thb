#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hamp2thb  ——  hamp.ai 展会摊位列表  ->  THBWiki 摊位表

功能
  * 从 hamp.ai（同人电子目录平台）抓取指定展会的全部摊位 / 社团
  * 合同展按「子活动」分别生成摊位表（京都合同 → 求代目的红茶会 / 科学世纪的露天咖啡座 …）
  * 自动在 THBWiki 上匹配对应词条与届次，给出应写入的页面名（如 求代目的红茶会/第15届摊位）
  * 转换为 THBWiki 现行 {{摊位列表}} + {{摊位信息}} 模板
  * 精确统计「摊位数」（含连摊、区间摊位）与「社团数」（按社团名去重）
  * 提供本地网页界面（--serve），体验接近 tool.thwiki.cc/event

口径说明
  * 摊位数按 hamp 官方的 spaceCount 累加（连摊算多个摊位）
  * 源数据写作 EX-01-04 的按连续 4 摊计：场地配置图上该区标「01 ～ 04」、
    一个社团占满四格，故连字符表示区间（官方列表其余 156 家校场都用逗号，
    唯独这家用连字符，同样印证）；可用 --no-range 关闭
  * 合摊（「A＆B」这种）默认**不拆**：团名里的 & / × / and 完全可能本身就是一个
    社团名，自动拆必然误伤。程序只列出「疑似合摊」候选，并拿现有页面同一摊位号的
    行数当旁证，由人在网页里逐条点「拆分」，或 CLI 用 --split-booth <摊位号>
  * 因此「社团数」把合摊按 1 家计，可能略小于真实值；「摊位数」不受影响，更可靠

用法
  python hamp2thb.py https://hamp.ai/event/kyouto2026 --split-dir out
  python hamp2thb.py kyouto2026 --split
  python hamp2thb.py kyouto2026 --out all.wiki        # 合并成一张表
  python hamp2thb.py --serve

仅依赖 Python 3.8+ 标准库。

作者：VincentDirac
许可：MIT
"""

__version__ = "1.0.0"
__author__ = "VincentDirac"

import argparse
import csv
import io
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

API_URL = "https://api.hamp.ai/graphql"
THB_API = "https://thwiki.cc/api.php"
THB_BASE = "https://thwiki.cc/"


def thb_page_url(page: str) -> str:
    """摊位词条的浏览地址（逐段百分号编码，保留路径里的 /）。"""
    return THB_BASE + urllib.parse.quote(page or "", safe="/")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# hamp 的显示值把 "01-04" 这种区间写法原样保留，结构化字段则拆成 "01,04" 并把
# spaceCount 记成 2。场地配置图确认：EX 区标「01 ～ 04」，一个社团占满四格，
# 即连字符表示连续区间；官方社团列表里其余 156 家校场用逗号、唯独这家用连字符，
# 也印证是刻意写法。因此默认按区间展开（4 摊）。可用 --no-range 关闭。
RANGE_AS_CONTINUOUS = True


# --------------------------------------------------------------------------
# GraphQL
# --------------------------------------------------------------------------

CIRCLE_FIELDS = """
    ownerName
    spaceNumber
    eventCircle {
      name
      penName
      spaceNumber
      spaceSuffix
      spaceCount
      hall
      spaceBlock
      socialUrls { service url isPublished }
      circle {
        websiteUrl
        twitterUrl
        pixivUrl
        boothUrl
        youTubeChannelUrl
        socialUrls { service url isPublished }
      }
    }
"""

Q_EVENT = """
query ($slug: String!, $limit: Int) {
  eventCircleList(slug: $slug, circleDisplayInfoLimit: $limit) {
    eventCircleList {
      circleCount
      event {
        id name slug eventDate endDate venue prefecture
        organizer websiteUrl twitterUrl
      }
      circleDisplayInfos { %s }
    }
    subEventCircleLists {
      circleCount
      subEvent { id name slug event { name slug eventDate } }
      eventBlocks { id name position }
      circleDisplayInfos { %s }
    }
  }
}
""" % (CIRCLE_FIELDS, CIRCLE_FIELDS)

Q_SUBEVENT = """
query ($sid: ID!, $limit: Int, $offset: Int) {
  subEventCircleList(subEventId: $sid, limit: $limit, offset: $offset) {
    circleList {
      circleCount
      circleDisplayInfos { %s }
    }
  }
}
""" % CIRCLE_FIELDS


class HampError(RuntimeError):
    pass


def gql(query: str, variables: Dict[str, Any], timeout: int = 40, retries: int = 3) -> Dict[str, Any]:
    """向 hamp.ai GraphQL 端点发请求（带简单重试）。"""
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        req = urllib.request.Request(API_URL, data=payload, headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://hamp.ai",
            "Referer": "https://hamp.ai/",
            "User-Agent": UA,
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("errors"):
                raise HampError("; ".join(e.get("message", "") for e in data["errors"]))
            return data.get("data") or {}
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            try:
                errs = json.loads(body).get("errors") or []
                msg = "; ".join(x.get("message", "") for x in errs) or body[:200]
            except Exception:
                msg = body[:200]
            # 4xx 一般是查询本身有问题，重试无意义
            if 400 <= e.code < 500 and e.code != 429:
                raise HampError("接口返回 %s：%s" % (e.code, msg))
            last_err = HampError("接口返回 %s：%s" % (e.code, msg))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last_err = e
        if attempt < retries - 1:
            time.sleep(1.2 * (attempt + 1))
    raise HampError("无法连接 hamp.ai 接口：%s" % last_err)


# --------------------------------------------------------------------------
# THBWiki：词条与届次匹配
# --------------------------------------------------------------------------

class ThbError(RuntimeError):
    pass


_thb_cache: Dict[str, Any] = {}


def thb_api(params: Dict[str, Any], timeout: int = 30, retries: int = 3) -> Dict[str, Any]:
    params = dict(params)
    params.setdefault("format", "json")
    params.setdefault("formatversion", "2")
    url = THB_API + "?" + urllib.parse.urlencode(params)
    last: Optional[Exception] = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:      # 网络问题时不影响主流程，但要重试几次
            last = e
            if attempt < retries - 1:
                time.sleep(1.0 * (attempt + 1))
    raise ThbError("THBWiki 查询失败：%s" % last)


def thb_search(term: str, limit: int = 6) -> List[str]:
    if not term.strip():
        return []
    d = thb_api({"action": "query", "list": "search", "srsearch": term,
                 "srlimit": limit, "srnamespace": 0})
    return [r["title"] for r in (d.get("query", {}).get("search") or [])]


def thb_content(title: str) -> str:
    d = thb_api({"action": "query", "prop": "revisions", "rvprop": "content",
                 "rvslots": "main", "titles": title, "redirects": 1})
    pages = d.get("query", {}).get("pages") or []
    if not pages or pages[0].get("missing"):
        return ""
    revs = pages[0].get("revisions") or []
    if not revs:
        return ""
    return (revs[0].get("slots", {}).get("main", {}) or {}).get("content", "")


def thb_page_rows(page: str) -> Dict[str, List[str]]:
    """读取现有摊位页，返回 {规范化摊位号: [社团名, ...]}。

    用途：判断某个疑似合摊「页面当年怎么写的」——同一摊位号出现两行，
    基本可以确认是合摊；只有一行则多半只是团名里带分隔符。
    """
    if not page:
        return {}
    try:
        content = thb_content(page)
    except Exception:
        return {}
    out: Dict[str, List[str]] = {}
    for m in re.finditer(r"\{\{摊位信息\|(.*?)\}\}", content, re.S):
        body = m.group(1)
        no = re.search(r"摊位编号\s*=\s*([^\n|]*)", body)
        nm = re.search(r"社团页面\s*=\s*([^\n|]*)", body)
        if not no:
            continue
        key = _booth_key(no.group(1))
        name = (nm.group(1).strip() if nm else "")
        out.setdefault(key, []).append(name)
    return out


_DATE_RE = re.compile(r"日期\s*=\s*(\d{4})-(\d{1,2})-(\d{1,2})")
_PAGE_RE = re.compile(r"摊位详细页面\s*=\s*([^|}\n]*)")
_COUNT_RE = re.compile(r"摊位数\s*=\s*(\d+)")


def parse_editions(content: str) -> List[Dict[str, Any]]:
    """从展会词条里解析 {{展会单届|日期=…|摊位数=…|摊位详细页面=/第N届摊位}}。"""
    out: List[Dict[str, Any]] = []
    if not content:
        return out
    marks = [m.start() for m in re.finditer(r"\{\{展会单届", content)]
    last_ed = 0
    for i, pos in enumerate(marks):
        end = marks[i + 1] if i + 1 < len(marks) else len(content)
        chunk = content[pos:end]
        md = _DATE_RE.search(chunk)
        if not md:
            continue
        y, m, d = (int(x) for x in md.groups())
        page = ""
        mp = _PAGE_RE.search(chunk)
        if mp:
            page = mp.group(1).strip()
        mc = _COUNT_RE.search(chunk)
        edition = ""
        inferred = False
        me = re.search(r"第\s*(\d+)\s*届", page)
        if me:
            edition = me.group(1)
        else:
            # 这一届的摊位子页还没建（常见于刚结束、还没人录的展会）。
            # 词条里的 {{展会单届}} 按届次先后排列，用上一届的届数 +1 推定最稳。
            edition = str(last_ed + 1 if last_ed else i + 1)
            inferred = True
        last_ed = int(edition) if edition.isdigit() else last_ed
        out.append({
            "date": "%04d-%02d-%02d" % (y, m, d),
            "page": page,
            "edition": edition,
            "count": int(mc.group(1)) if mc else 0,
            "inferred": inferred,
        })
    return out


def _search_terms(name: str) -> List[str]:
    """把子活动名整理成可用于 THBWiki 搜索的关键词。"""
    base = (name or "").strip()
    terms = [base]
    s = re.sub(r"[（(][^）)]*[)）]", "", base).strip()
    s = re.sub(r"^第\s*[0-9０-９一二三四五六七八九十百]+\s*回\s*", "", s).strip()
    s = re.sub(r"(第\s*[0-9０-９一二三四五六七八九十百]+\s*回"
               r"|[0-9]+\s*回目|[一二三四五六七八九十]+\s*廻目"
               r"|[0-9]+\s*回)\s*$", "", s).strip()
    if s != base:
        terms.append(s)
    s2 = re.sub(r"\s+[0-9]+\s*$", "", s).strip()
    if s2 and s2 not in terms:
        terms.append(s2)
    # 「時砂夢星2」「レミフラ晩餐会2」这类把届数直接粘在名字后面的写法：
    # 去掉尾数再搜一次（放最后，前面的精确搜索没结果时才用得上）
    s3 = re.sub(r"(?<=[^\s0-9])[0-9]{1,2}$", "", s2 or s).strip()
    if s3 and len(s3) >= 2 and s3 not in terms:
        terms.append(s3)
    return [t for t in terms if t]


@dataclass
class ThbMatch:
    title: str = ""
    page: str = ""
    edition: str = ""
    page_count: int = 0
    note: str = ""
    ok: bool = False


def resolve_thbwiki(name: str, date: str) -> ThbMatch:
    """在 THBWiki 上找该活动对应的词条与届次。

    判据：词条里的 {{展会单届}} 日期与展会日期一致才认，避免抓错同名词条。
    """
    key = "%s|%s" % (name, date)
    if key in _thb_cache:
        return _thb_cache[key]

    res = ThbMatch()
    best: Optional[ThbMatch] = None
    tried: List[str] = []
    try:
        for term in _search_terms(name):
            titles: List[str] = []
            # 先搜「<名字> 摊位」：展会词条里都写着「摊位详细页面」，
            # 能把被大量社团词条压下去的展会本体捞上来（例大祭就是这样找到的）
            for t2 in thb_search(term + " 摊位") + thb_search(term):
                if t2 not in titles:
                    titles.append(t2)
            if not titles:
                continue
            # 完全同名的词条优先，其余保持搜索排序
            titles = sorted(titles, key=lambda t: 0 if t.strip() == term.strip() else 1)
            for title in titles[:5]:
                if title in tried or len(tried) >= 12:   # 控制请求量
                    continue
                tried.append(title)
                content = thb_content(title)
                time.sleep(0.2)
                eds = parse_editions(content)
                if not eds:
                    continue
                hit = next((e for e in eds if e["date"] == date), None)
                if hit:
                    res.title = title
                    res.edition = hit["edition"]
                    page = hit["page"]
                    if not page and hit.get("edition"):
                        # 这一届还没建摊位子页：按命名约定给出「/第N届摊位」，
                        # 用户新建页面时直接用这个名字，不用再猜届次。
                        page = "/第%s届摊位" % hit["edition"]
                        res.note = ("词条「%s」里 %s 这一届还没有摊位子页，"
                                    "已按约定命名为 %s%s" % (title, date, title, page))
                    elif hit.get("inferred"):
                        res.note = ("词条「%s」里 %s 这一届没写摊位详细页面，"
                                    "届次按 {{展会单届}} 的顺序推定为第%s届"
                                    % (title, date, hit["edition"]))
                    res.page = (title + page) if page.startswith("/") else page
                    res.page_count = hit["count"]
                    res.ok = bool(res.page)
                    _thb_cache[key] = res
                    return res
                if best is None:
                    latest = max(eds, key=lambda e: e["date"])
                    best = ThbMatch(
                        title=title,
                        note=("词条「%s」里没有 %s 这一届（已有最新为 %s），请手工确认届次"
                              % (title, date, latest["date"])),
                    )
            if len(tried) >= 12:
                break
    except ThbError as e:
        res.note = str(e)
        _thb_cache[key] = res
        return res
    if best is not None:
        res = best
    if not res.note and not res.ok:
        res.note = "THBWiki 上未找到对应词条"
    _thb_cache[key] = res
    return res


# --------------------------------------------------------------------------
# 数据模型
# --------------------------------------------------------------------------

@dataclass
class Circle:
    booth: str                 # 摊位编号，如 "求-01" / "求-07,08" / "EX-01,02,03,04"
    name: str                  # 社团名（THBWiki「社团页面」用）
    pen: str = ""              # 笔名 / 参加者名
    block: str = ""            # 区块（求、秘、封、A、東1 …）
    hall: str = ""
    spaces: int = 1            # 该社团占用的摊位数
    urls: List[Dict[str, Any]] = field(default_factory=list)
    sub: str = ""              # 所属子活动
    note: str = ""             # 该条目的数据说明（如"源数据写作 EX-01-04"）
    remark: str = ""           # 写入 {{摊位信息}} 的「备注」（合摊说明等）
    counts: bool = True        # 统计摊位数时是否计入（合摊拆行后只有首行计入）
    disp: str = ""             # 官方原始写法（如 "EX-01-04"），写进 wikitext 时用它

    def links(self, limit: int = 2) -> List[Tuple[str, str]]:
        """按优先级挑出官网链接，返回 [(url, 平台名)]。

        顺序：社团官网 > Pixiv > Twitter/X > 其他平台。
        THBWiki 的 {{摊位信息}} 里「官网」是「官网页面」那一列，放社团主页最合适，
        Pixiv／Twitter(X) 作为补充。
        """
        rows = [u for u in self.urls if u.get("url") and u.get("isPublished", True)]
        if not rows:
            return []
        seen = set()
        out: List[Tuple[str, str]] = []
        for u in sorted(rows, key=_site_rank):
            url = u["url"].strip()
            if url in seen:
                continue
            seen.add(url)
            out.append((url, _platform_label(u)))
            if limit and len(out) >= limit:
                break
        return out


# 平台中文标签：与 THBWiki 摊位表现有页面的写法保持一致
_PLATFORM_RULES: List[Tuple[Tuple[str, ...], str]] = [
    (("weibo.com", "weibo.cn"), "微博"),
    (("pixiv.",), "Pixiv"),
    (("bilibili.com",), "bilibili"),
    (("nicovideo.jp", "nico.ms"), "NicoNico"),
    (("circle.ms",), "Circle.ms"),
    (("youtube.com", "youtu.be"), "YouTube"),
    (("booth.pm",), "BOOTH"),
    (("skeb.jp",), "Skeb"),
    (("fanbox.cc",), "FANBOX"),
    (("fantia.jp",), "Fantia"),
    (("misskey",), "Misskey"),
    (("bsky.app",), "Bluesky"),
    (("instagram.com",), "Instagram"),
    (("tumblr.com",), "Tumblr"),
    (("mastodon",), "Mastodon"),
    (("patreon.com",), "Patreon"),
]


def _host_of(url: str) -> str:
    """取域名（用来精确区分 x.com / twitter.com，避免 "phoenix.com" 这类误命中）。"""
    try:
        h = urllib.parse.urlparse(url if "//" in url else "//" + url).hostname or ""
    except ValueError:
        return ""
    return h.lower()


def _platform_label(u: Dict[str, Any]) -> str:
    """把链接归类成摊位表里用的平台名（以域名为准，service 名作补充）。

    推特统一写「X」：现有摊位页里 33 处全是 `|官网 = https://x.com/xxx X`，
    没有一处写「推特」；twitter.com 的老链接也一并标成 X，免得同一列混着两种写法。
    """
    url = (u.get("url") or "").lower()
    svc = (u.get("service") or "").lower()
    host = _host_of(url)
    if host in ("x.com", "twitter.com") or host.endswith(".x.com") or host.endswith(".twitter.com"):
        return "X"
    for keys, label in _PLATFORM_RULES:
        if any(k in url for k in keys):
            return label
    if "pixiv" in svc:
        return "Pixiv"
    if svc in ("x", "twitter"):
        return "X"
    if "ニコニコ" in (u.get("service") or ""):
        return "NicoNico"
    return "官网"


_RANK = {"官网": 0, "Pixiv": 1, "X": 2}


def _site_rank(u: Dict[str, Any]):
    label = _platform_label(u)
    return (_RANK.get(label, 3), 0 if "http" in (u.get("url") or "") else 1)


@dataclass
class EventInfo:
    slug: str
    name: str
    date: str = ""
    end_date: str = ""
    venue: str = ""
    prefecture: str = ""
    organizer: str = ""
    website: str = ""
    twitter: str = ""
    event_id: str = ""
    reported_count: int = 0


@dataclass
class Group:
    """一个摊位表的单位：合同展的某个子活动，或单一展会本身。"""
    name: str
    slug: str = ""
    circles: List[Circle] = field(default_factory=list)
    blocks: List[str] = field(default_factory=list)
    page: str = ""             # THBWiki 页面名，如 求代目的红茶会/第15届摊位
    edition: str = ""          # 活动届数
    page_count: int = 0        # 该页面目前记载的摊位数（用于核对）
    note: str = ""             # 匹配说明
    page_rows: Dict[str, List[str]] = field(default_factory=dict, repr=False)
    rows_loaded: bool = field(default=False, repr=False)
    source: str = ""           # 摊位列表参考来源链接（hamp 对应页面）

    def stats(self) -> Dict[str, Any]:
        return compute_stats(self.circles)


@dataclass
class EventData:
    event: EventInfo
    groups: List[Group] = field(default_factory=list)
    warn: List[str] = field(default_factory=list)

    @property
    def circles(self) -> List[Circle]:
        out: List[Circle] = []
        for g in self.groups:
            out.extend(g.circles)
        return out


# --------------------------------------------------------------------------
# 抓取
# --------------------------------------------------------------------------

def parse_slug(text: str) -> str:
    """从 hamp 链接 / 纯 slug 中取出展会标识。"""
    text = (text or "").strip()
    if not text:
        return ""
    if text.startswith("http"):
        path = urllib.parse.urlparse(text).path
        m = re.search(r"/(?:event|e)/([A-Za-z0-9_-]+)", path)
        if m:
            return m.group(1)
    if "/" in text:
        parts = [p for p in text.split("/") if p]
        if parts:
            return parts[-1]
    return text


def _q(s: str) -> str:
    """转义 URL 查询值里会截断链接的字符。

    中文／日文保持原样（和现有 wiki 页面 `?subEvent=科学世紀のカフェテラス` 一致），
    只转义空格、&、#、? 这类真正会破坏链接的字符。
    """
    return "".join("%%%02X" % ord(ch) if ch in " %&?#=+" else ch for ch in (s or ""))


def hamp_url(slug: str, sub: str = "") -> str:
    """hamp 展会页链接；子活动带上 ?subEvent=<子活动名>。"""
    slug = (slug or "").strip()
    if not slug:
        return ""
    url = "https://hamp.ai/event/" + slug
    if sub:
        url += "?subEvent=" + _q(sub)
    return url


def _url_ok(url: str) -> bool:
    """过滤空链接、「只有域名」和「编号为 0」的占位链接。

    hamp 对没填主页的社团会给 `https://www.pixiv.net/users/0`、
    `https://twitter.com/0` 这类编号为 0 的地址，看着像正常链接，
    写进摊位表就是死链，所以末段为 0 的一律当作没填。
    """
    u = (url or "").strip()
    if not u.lower().startswith("http"):
        return False
    p = urllib.parse.urlparse(u)
    if not p.netloc:
        return False
    if p.path.strip("/") == "" and not p.query:
        return False
    segs = [s for s in p.path.split("/") if s]
    if segs and segs[-1] == "0" and not p.query:
        return False
    return True


def _merge_urls(ec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """收集社团链接：先取本次参展填的，再补社团主页上挂的。

    hamp 有两种存法：活动摊位上的 `eventCircle.socialUrls`（主办方/社团本次填的），
    以及社团自身资料的 `circle.{websiteUrl,twitterUrl,pixivUrl,boothUrl,...}`。
    很多人只在社团资料里挂 X / Pixiv，摊位上没填，所以只读前者会漏。
    """
    out: List[Dict[str, Any]] = []
    seen = set()
    labels = set()

    def add(service: str, url: Any, only_new_label: bool = False) -> None:
        if not _url_ok(url or ""):
            return
        key = url.strip().rstrip("/").lower()
        if key in seen:
            return
        label = _platform_label({"url": url, "service": service})
        # 社团资料里的链接只是补漏：同一平台已经有一条就不再追加，免得一列里两个 X
        if only_new_label and label in labels:
            return
        seen.add(key)
        labels.add(label)
        out.append({"service": service, "url": url.strip(), "isPublished": True})

    for item in (ec.get("socialUrls") or []):
        if isinstance(item, dict) and item.get("isPublished", True):
            add(item.get("service") or "", item.get("url"))

    circle = ec.get("circle") or {}
    for field, svc in (("websiteUrl", "website"), ("twitterUrl", "twitter"),
                       ("pixivUrl", "pixiv"), ("boothUrl", "booth"),
                       ("youTubeChannelUrl", "youtube")):
        add(svc, circle.get(field), only_new_label=True)
    for item in (circle.get("socialUrls") or []):
        if isinstance(item, dict) and item.get("isPublished", True):
            add(item.get("service") or "", item.get("url"), only_new_label=True)
    return out


def _to_circle(raw: Dict[str, Any], sub: str = "") -> Optional[Circle]:
    ec = raw.get("eventCircle") or {}
    name = (ec.get("name") or "").strip()
    pen = (ec.get("penName") or raw.get("ownerName") or "").strip()
    if not name:
        name = pen

    block = (ec.get("spaceBlock") or "").strip()
    num = (ec.get("spaceNumber") or "").strip()
    suffix = (ec.get("spaceSuffix") or "").strip()
    disp = (raw.get("spaceNumber") or "").strip()

    # 结构化字段是逗号分隔、且补足了前导零（カ-1 -> カ-01）
    nums = [t.strip() for t in re.split(r"[,\s]+", num) if t.strip()]
    cnt = ec.get("spaceCount")
    cnt = int(cnt) if isinstance(cnt, int) and cnt > 0 else 0
    note = ""

    # 区间识别：显示值里出现「数字-数字」，且该连字符不是区块分隔符。
    # 不写死 EX 区：任何「夢6-7」「A-01-04」这种写法都按连续区间处理。
    tail = disp
    if block and disp.startswith(block + "-"):
        tail = disp[len(block) + 1:]
    range_hit = False
    if RANGE_AS_CONTINUOUS and tail:
        m = re.fullmatch(r"(?P<pre>[^\d]*?)(?P<a>\d+)\s*-\s*(?P<b>\d+)(?P<post>[^0-9]*)", tail)
        if m:
            a, b, extra = int(m.group("a")), int(m.group("b")), m.group("post")
            span = b - a + 1
            # 连字符可能表示连续区间（hamp 有时只把端点记进 spaceCount）。
            # 上限 20 只是防止异常数据把表格撑爆，正常区间远小于此。
            if b > a and span != cnt and span <= 20:
                width = len(m.group("a"))
                nums = [str(i).zfill(width) for i in range(a, b + 1)]
                note = ("源数据写作 %s（%d-%d 连续），按 %d 摊计；hamp 的 spaceCount 为 %d"
                        % (disp, a, b, span, cnt))
                cnt = span
                range_hit = True
                if extra:
                    suffix = extra

    # 摊位号一律照抄官方显示值：hamp 的结构化字段会补零（弾/01 → 弾-01），
    # 和页面实际写法（弾1、火1,2）不一致，所以只在没有显示值时才用结构化字段拼。
    if disp:
        booth = disp
    elif block and nums:
        booth = "%s-%s%s" % (block, ",".join(nums), suffix)
    elif nums:
        booth = ",".join(nums) + suffix
    else:
        booth = block
    if not name and not booth:
        return None

    return Circle(
        booth=booth,
        name=name or "(未命名)",
        pen=pen,
        block=block,
        hall=(ec.get("hall") or "").strip(),
        spaces=cnt or len(nums) or 1,
        urls=_merge_urls(ec),
        sub=sub,
        note=note,
        disp=disp,
    )


# 这些分隔符既可能是合摊，也可能只是社名的一部分
# （「疲弊倶楽部&くりきんどりる」「A/B」「×」都可能本身就是一个团名），
# 所以只做候选提示，绝不自动拆分。
#
# 每条规则 = (正则, 机器可读的键, 中文说明, 置信度)。
# 置信度评估依据：
#   高 — 几乎只用在「两家并列」的写法：全角 ＆、两侧留空格的 &。
#   中 — 多数是并列，但单个团名也会用：全角 ＋（常作名字后缀，如「LOW＋」）、
#        顿号、两侧空格的 x/×（合作）、vs、两侧空格的斜杠、逗号（全角/半角）、裸 &。
#   低 — 更可能是团名本身的一部分：and/or/with 等英文短语、全角 ／、裸 /、
#        间隔号 ・（外文名音节分隔）、と（日文里常出现在普通词组中）。
_JOINT_RULES: List[Tuple["re.Pattern[str]", str, str, str]] = [
    (re.compile(r"\s*[＆]\s*"), "fw_amp", "全角 ＆", "高"),
    (re.compile(r"\s+&\s+"), "amp_spaced", "空格 & 空格", "高"),
    (re.compile(r"\s*[＋]\s*"), "fw_plus", "全角 ＋", "中"),
    (re.compile(r"\s*、\s*"), "comma_ja", "顿号「、」", "中"),
    (re.compile(r"\s+[x×✕]\s+", re.I), "x_space", "空格 x / ×", "中"),
    (re.compile(r"\s+vs\.?\s+", re.I), "vs", "vs（对决）", "中"),
    (re.compile(r"\s+/\s+"), "slash_spaced", "空格斜杠", "中"),
    (re.compile(r"\s*，\s*"), "fw_comma", "全角逗号 ，", "中"),
    (re.compile(r"\s*,\s*"), "comma", "半角逗号 ,", "中"),
    (re.compile(r"&"), "amp", "裸 &", "中"),
    (re.compile(r"\s+(?:and|or|with)\s+", re.I), "conj", "英文连词 and/or/with", "低"),
    (re.compile(r"\s*／\s*"), "fw_slash", "全角斜杠 ／", "低"),
    (re.compile(r"/"), "slash", "裸 /", "低"),
    # 间隔号多用于外文名的音节分隔（マエリベリー・レストラン），也可能连着两家
    (re.compile(r"\s*[・·･]\s*"), "dot", "间隔号 ・", "低"),
    # 「AとB」的 と 只在两侧都不是平假名时才当连接词，否则会切碎
    # 「にゃんとかしたい」「はにーぽけっと」这类正常团名
    (re.compile(r"(?<=[^\u3041-\u3096])と(?=[^\u3041-\u3096])"), "to", "と（日文和）", "低"),
]

_CONF_KEY = {"高": "high", "中": "mid", "低": "low"}
_CONF_RANK = {"高": 3, "中": 2, "低": 1}


# 判断「这一段是不是社团名」：至少含一个假名／汉字／字母／数字
_WORD_RE = re.compile(r"[0-9A-Za-z\u3040-\u30ff\u3400-\u9fff]")


def _split_keep_edges(rx: "re.Pattern[str]", name: str) -> List[str]:
    """按分隔符切开团名，但只切「两侧都还有内容」的位置。

    出现在开头或结尾的分隔符属于相邻团名本身，不当作拆点：
    「常葉日和＆LOW＋」里的 ＋ 在末尾，结果是 常葉日和 / LOW＋，而不是把 ＋ 丢掉。
    """
    parts: List[str] = []
    buf = ""
    pos = 0
    for m in rx.finditer(name):
        buf += name[pos:m.start()]
        pos = m.end()
        if _WORD_RE.search(buf) and _WORD_RE.search(name[pos:]):
            parts.append(buf)
            buf = ""
        else:
            buf += m.group(0)
    parts.append(buf + name[pos:])
    return [p.strip() for p in parts if p.strip()]


def joint_hint(name: str) -> Optional[Dict[str, Any]]:
    """判断社团名是否「可能」是合摊，返回命中的规则与拆分建议。

    只按分隔符切成若干段，不做任何语义判断——是否真的两家，交给人看。
    """
    for rx, key, label, conf in _JOINT_RULES:
        if not rx.search(name or ""):
            continue
        # 纯标点（「でんき煌々と。」里的「。」）不算一家社团
        parts = [p for p in _split_keep_edges(rx, name) if _WORD_RE.search(p)]
        if len(parts) < 2:
            continue
        return {"parts": parts, "reason": label, "reason_key": key,
                "confidence": conf, "conf_key": _CONF_KEY[conf]}
    return None


def split_selected(circles: List[Circle], booths: set) -> List[Circle]:
    """只拆分指定的摊位（用户逐条确认过的），其余原样保留。

    THBWiki 现行页面的写法是：摊位号相同、每个社团一行、备注写「与[[X]]合摊」。
    """
    out: List[Circle] = []
    for c in circles:
        hint = joint_hint(c.name) if c.booth in booths else None
        if not hint:
            out.append(c)
            continue
        parts = hint["parts"]
        for part in parts:
            others = "、".join("[[%s]]" % x for x in parts if x != part)
            out.append(Circle(booth=c.booth, name=part, pen=c.pen, block=c.block,
                              hall=c.hall, spaces=c.spaces, urls=c.urls, sub=c.sub,
                              note=c.note, remark="与%s合摊" % others,
                              counts=(part == parts[0]),   # 摊位只算一次
                              disp=c.disp))
    return out


def split_all(circles: List[Circle]) -> Tuple[List[Circle], int]:
    """按检测结果把所有候选都拆开（CLI 的 --split-joint，谨慎使用）。"""
    booths = {c.booth for c in circles if joint_hint(c.name)}
    return split_selected(circles, booths), len(booths)


def _booth_key(booth: str) -> str:
    """把 "EX-01,02,03,04" 与页面上的 "EX-01<br />EX-02…" 或 "EX-01-04" 归一到同一把钥匙。"""
    b = re.sub(r"<br\s*/?>", ",", booth or "").replace(" ", "")
    # 连字符可有可无：页面写 弾-01、hamp 写 弾1，都要归一到 弾:1
    m = re.match(r"^(.*?)-?((?:\d+(?:[-‑–]\d+)?\s*,?\s*)+)([^\d,]*)$", b)
    if not m:
        return b
    nums = set()
    for a, c in re.findall(r"(\d+)(?:\s*[-‑–]\s*(\d+))?", m.group(2)):
        if c:
            nums.update(range(int(a), int(c) + 1))
        else:
            nums.add(int(a))
    return "%s:%s" % (m.group(1), ",".join(str(n) for n in sorted(nums)))


def annotate_joints(joints: List[Dict[str, Any]],
                    page_rows: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    """给每个候选补上「现有页面怎么写的」证据，供人工一眼判断。"""
    for j in joints:
        rows = page_rows.get(_booth_key(j.get("booth") or "")) or []
        j["page_rows"] = len(rows)
        if len(rows) >= 2:
            j["page_hint"] = "现有页面此处有 %d 行，倾向合摊" % len(rows)
            j["verdict"] = "likely"
        elif len(rows) == 1:
            j["page_hint"] = "现有页面此处只有 1 行，可能只是团名带分隔符"
            j["verdict"] = "unlikely"
        else:
            j["page_hint"] = ""
            j["verdict"] = ""
    return joints


def _dedup(circles: List[Circle]) -> List[Circle]:
    out: List[Circle] = []
    seen = set()
    for c in circles:
        key = (c.booth, c.name)
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


_LABEL_RE = re.compile(r"^\s*【.*】\s*$")


def _is_grouping_label(name: str) -> bool:
    """识别「按名字分组」用的伪子活动。

    例大祭把摊位切成【あ〜く】【A-G】这样的五十音分组，它们不是独立的展会，
    不能各生成一张摊位表；而京都合同下的求代目的红茶会等才是真子活动。
    """
    n = name or ""
    return bool(_LABEL_RE.match(n)) or "〜" in n or "～" in n


def _fetch_sub_event(sid: str, total: int, sname: str, log) -> List[Circle]:
    """分页拉取某个子活动的全部摊位（大展会主列表会被截断时使用）。"""
    circles: List[Circle] = []
    seen = set()
    offset = 0
    page = 500
    while True:
        d = gql(Q_SUBEVENT, {"sid": sid, "limit": page, "offset": offset})
        cl = (d.get("subEventCircleList") or {}).get("circleList") or {}
        rows = cl.get("circleDisplayInfos") or []
        if not rows:
            break
        for r in rows:
            c = _to_circle(r, sub=sname)
            if not c:
                continue
            key = (c.booth, c.name)
            if key in seen:
                continue
            seen.add(key)
            circles.append(c)
        offset += len(rows)
        total = int(cl.get("circleCount") or total or 0)
        if len(rows) < page or (total and offset >= total):
            break
    log("    %s：%d" % (sname or sid, len(circles)))
    return circles


def fetch_event(slug: str, verbose: bool = True) -> EventData:
    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr)

    log("→ 读取展会：%s" % slug)
    try:
        data = gql(Q_EVENT, {"slug": slug, "limit": 20000})
    except HampError as e:
        msg = str(e)
        if "見つかりません" in msg or "not found" in msg.lower():
            raise HampError("hamp 上找不到展会「%s」，请检查链接或 slug 是否正确。" % slug)
        raise
    root = data.get("eventCircleList") or {}
    main = root.get("eventCircleList")
    if not main:
        raise HampError("找不到展会「%s」。请确认链接或 slug 是否正确。" % slug)

    ev = main.get("event") or {}
    info = EventInfo(
        slug=ev.get("slug") or slug,
        name=ev.get("name") or slug,
        date=ev.get("eventDate") or "",
        end_date=ev.get("endDate") or "",
        venue=ev.get("venue") or "",
        prefecture=ev.get("prefecture") or "",
        organizer=ev.get("organizer") or "",
        website=ev.get("websiteUrl") or "",
        twitter=ev.get("twitterUrl") or "",
        event_id=ev.get("id") or "",
        reported_count=int(main.get("circleCount") or 0),
    )
    log("  展会：%s（%s）" % (info.name, info.date))

    subs = [s for s in (root.get("subEventCircleLists") or []) if s]
    groups: List[Group] = []

    def src(name: str) -> str:
        """摊位列表参考来源：整场用事件页，子活动带 ?subEvent=<子活动名>。"""
        return hamp_url(info.slug or slug, "" if name == info.name else name)

    if subs:
        labelled = [s for s in subs if _is_grouping_label(((s.get("subEvent") or {}).get("name") or ""))]
        real = [s for s in subs if s not in labelled]
        if real:
            log("  子活动 %d 个，按子活动分别整理：" % len(real))
        for s in real:
            se = s.get("subEvent") or {}
            sname = (se.get("name") or "").strip() or (se.get("slug") or "")
            total = int(s.get("circleCount") or 0)
            rows = s.get("circleDisplayInfos") or []
            if total and len(rows) < total:
                circles = _fetch_sub_event(se.get("id") or "", total, sname, log)
            else:
                circles = _dedup([c for c in (_to_circle(r, sname) for r in rows) if c])
                log("    %s：%d" % (sname, len(circles)))
            # 区块顺序以 position 为准（莱/蓬 这类单字区块的数组顺序未必是场地顺序）
            raw_blocks = s.get("eventBlocks") or []
            raw_blocks = sorted(raw_blocks, key=lambda b: (b.get("position") is None,
                                                           b.get("position") or 0))
            blocks = [(b.get("name") or "").strip() for b in raw_blocks]
            groups.append(Group(name=sname, slug=(se.get("slug") or ""),
                                circles=circles, blocks=[b for b in blocks if b],
                                source=src(sname)))

        if labelled:
            # 这些只是按名字/类别切的分组，合起来才是这个展会本身
            merged: List[Circle] = []
            blocks: List[Tuple[Any, str]] = []
            for s in labelled:
                se = s.get("subEvent") or {}
                total = int(s.get("circleCount") or 0)
                rows = s.get("circleDisplayInfos") or []
                if total and len(rows) < total:
                    merged.extend(_fetch_sub_event(se.get("id") or "", total, "", log))
                else:
                    merged.extend(c for c in (_to_circle(r) for r in rows) if c)
                for b in (s.get("eventBlocks") or []):
                    blocks.append(((b.get("position") if b.get("position") is not None else 9999),
                                   (b.get("name") or "").strip()))
            blocks.sort(key=lambda x: x[0])
            order = [n for _, n in blocks if n]
            log("  另有 %d 个按名字切分的分组，合并为本展会：%d 条"
                % (len(labelled), len(merged)))
            groups.append(Group(name=info.name, slug=info.slug,
                                circles=_dedup(merged), blocks=order,
                                source=src(info.name)))
    else:
        rows = main.get("circleDisplayInfos") or []
        circles = _dedup([c for c in (_to_circle(r) for r in rows) if c])
        groups.append(Group(name=info.name, slug=info.slug, circles=circles,
                            source=src(info.name)))

    # 主列表里可能存在没归入任何子活动的条目，兜底收进来
    known = {(c.booth, c.name) for g in groups for c in g.circles}
    rest = [c for c in (_to_circle(r) for r in (main.get("circleDisplayInfos") or [])) if c]
    rest = [c for c in rest if (c.booth, c.name) not in known]
    if rest and subs:
        log("  另有 %d 条未归入任何子活动，单独成组" % len(rest))
        groups.append(Group(name="未分组", slug="", circles=_dedup(rest),
                            source=hamp_url(info.slug or slug)))

    groups = [g for g in groups if g.circles] or groups

    warn: List[str] = []
    total_entries = sum(len(g.circles) for g in groups)
    if not total_entries:
        warn.append("该展会当前没有可公开读取的摊位信息（配置可能尚未公布，或需登录）。")
    elif info.reported_count and total_entries < info.reported_count:
        warn.append("官方计数为 %d 个社团，实际抓到 %d 条，可能有未公开或未排位的摊位。"
                    % (info.reported_count, total_entries))

    return EventData(event=info, groups=groups, warn=warn)


# --------------------------------------------------------------------------
# 转换 & 统计
# --------------------------------------------------------------------------

def booth_span(booth: str) -> int:
    """按摊位号文本推算摊位数：列出几个编号就是几摊。"""
    m = re.search(r"(\d+(?:\s*,\s*\d+)+)", booth or "")
    if m:
        return len([t for t in m.group(1).split(",") if t.strip()])
    m = re.search(r"(\d+)\s*-\s*(\d+)", booth or "")
    if m and int(m.group(2)) > int(m.group(1)):
        return int(m.group(2)) - int(m.group(1)) + 1
    return 1


def natural_key(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s or "")]


def sort_circles(circles: List[Circle], mode: str = "auto",
                 blocks: Optional[List[str]] = None) -> List[Circle]:
    """排序。auto 会优先按 hamp 给出的区块顺序（秘→封→倶…），与现有摊位页一致。"""
    if mode == "none":
        return list(circles)
    use_block = mode == "block" or (mode == "auto" and bool(blocks))
    if use_block:
        order: Dict[str, int] = {}
        for b in (blocks or []):
            order.setdefault(b, len(order))
        for c in circles:          # 未在区块表里的，按出现顺序补在后面
            order.setdefault(c.block, len(order))
        return sorted(circles, key=lambda c: (order.get(c.block, 9999), natural_key(c.booth)))
    return sorted(circles, key=lambda c: natural_key(c.booth))


def booth_lines(booth: str, expand: bool = False) -> str:
    """摊位编号的写法。

    默认原样输出（官方怎么写就怎么写）："文-01,02" 保持逗号、"EX-01-04" 保持连字符，
    这与 THBWiki 现有摊位页一致（例：文文。新闻友人集会/第17届摊位 里就是
    `|摊位编号 = 文-01,02` 与 `|摊位编号 = EX-01-04`）。

    expand=True 时才拆成逐摊一行（"文-01<br />文-02"），好处是语义子对象里的
    摊位编号会按摊拆成「文-01，文-02」，便于按单个摊位查询；但版面上会变成两行，
    与现有页面的观感不同，所以只作为可选项。
    """
    if not expand:
        return booth
    m = re.match(r"^(.*?)(\d+(?:\s*,\s*\d+)+)([^0-9]*)$", booth or "")
    if not m:
        return booth
    prefix, nums, suffix = m.group(1), m.group(2), m.group(3)
    parts = [p.strip() for p in nums.split(",") if p.strip()]
    if len(parts) < 2:
        return booth
    # 必须与 {{摊位信息}} 内部 arraymap 的分隔符一致（"<br />"，带空格）
    return "<br />".join(prefix + p + suffix for p in parts)


def build_wikitext(circles: List[Circle], edition: str = "", title: str = "",
                   sites: int = 2, empty_site: bool = False,
                   compact: bool = False, split_booth: bool = False,
                   source: str = "") -> str:
    """生成 THBWiki 现行 {{摊位列表}} 代码。

    现行模板（2025 版）已不再接受「活动系列」参数（会自动取页面根名），
    并新增了「宣传页面」「备注」两列，所以这里不再输出 |活动系列=。
    摊位编号默认照抄官方写法（逗号／连字符原样保留），多个官网链接用中文逗号分隔。
    模板前一行写「摊位列表参考来源：<hamp 链接>」，与现有页面的写法一致。
    """
    out: List[str] = []
    if source:
        out.append("摊位列表参考来源：%s" % source)
    head = "{{摊位列表|\n"
    if title:
        head += "|标题 = %s\n" % title
    head += "|活动届数 = %s\n|摊位 = \n" % (edition or "")
    out.append(head)

    for c in circles:
        links = [] if empty_site else c.links(sites)
        site_field = "，".join("%s %s" % (u, l) for u, l in links)
        block = [
            "{{摊位信息|",
            "|摊位编号 = %s" % booth_lines(c.disp or c.booth, expand=split_booth),
            "|社团页面 = %s" % c.name,
        ]
        if site_field or not compact:
            block.append("|官网 = %s" % site_field)
        if not compact:
            block.append("|宣传 = ")
        # 精简模式只省略空的宣传/备注；拆分合摊时备注里有「与[[X]]合摊」，不能丢
        if c.remark or not compact:
            block.append("|备注 = %s" % c.remark)
        block.append("}}")
        out.append("\n".join(block))

    out.append("}}")
    return "".join(x if x.endswith("\n") else x + "\n" for x in out).rstrip("\n") + "\n"


def compute_stats(circles: List[Circle]) -> Dict[str, Any]:
    spaces = sum((c.spaces if c.spaces else booth_span(c.booth)) for c in circles if c.counts)
    spaces_by_text = sum(booth_span(c.booth) for c in circles if c.counts)
    names = {c.name for c in circles if c.name}
    dup_names: Dict[str, int] = {}
    for c in circles:
        dup_names[c.name] = dup_names.get(c.name, 0) + 1
    blocks: Dict[str, int] = {}
    for c in circles:
        blocks[c.block or "(无)"] = blocks.get(c.block or "(无)", 0) + 1
    multi = sum(1 for c in circles if (c.spaces or 1) > 1)
    # 编号文本与官方摊位数不一致的条目（例大祭这类「宽摊位」把 2 摊写成 1 个号）
    odd = [c.booth for c in circles
           if c.counts and c.spaces and booth_span(c.booth) != c.spaces]
    # 疑似合摊（仅提示，不自动拆）：合摊按一家社团计，所以社团数偏「少」是正常的
    joints = [{"booth": c.booth, "name": c.name, "spaces": c.spaces or booth_span(c.booth),
               **(joint_hint(c.name) or {})} for c in circles if joint_hint(c.name)]
    return {
        "spaces": spaces,            # 摊位数
        "spaces_by_text": spaces_by_text,  # 按摊位号文本推算
        "circles": len(names),       # 社团数（按社团名去重，合摊算一家）
        "entries": len(circles),     # 条目数
        "blocks": len(blocks),
        "multi_space_circles": multi,
        "duplicated": {k: v for k, v in dup_names.items() if v > 1},
        "odd_booths": odd,
        "joints": joints,
        "block_detail": blocks,
    }


def to_csv(circles: List[Circle]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["摊位编号", "社团名", "笔名", "区块", "摊位数量", "子活动", "官网"])
    for c in circles:
        links = c.links(1)
        url, label = links[0] if links else ("", "")
        w.writerow([c.disp or c.booth, c.name, c.pen, c.block, c.spaces or booth_span(c.booth),
                    c.sub, ("%s %s" % (url, label)).strip()])
    return buf.getvalue()


def to_json(ev: EventData) -> str:
    return json.dumps({
        "event": ev.event.__dict__,
        "groups": [{
            "name": g.name,
            "slug": g.slug,
            "page": g.page,
            "edition": g.edition,
            "pageCount": g.page_count,
            "note": g.note,
            "stats": g.stats(),
            "circles": [{
                "booth": c.booth, "name": c.name, "penName": c.pen, "block": c.block,
                "hall": c.hall, "spaces": c.spaces, "subEvent": c.sub,
                "socialUrls": c.urls,
            } for c in g.circles],
        } for g in ev.groups],
        "stats": compute_stats(ev.circles),
    }, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# 页码匹配 / 报告
# --------------------------------------------------------------------------

def apply_thbwiki(ev: EventData, verbose: bool = True) -> None:
    """给每个组补上 THBWiki 页面名与届次。"""
    for g in ev.groups:
        m = resolve_thbwiki(g.name, ev.event.date)
        g.page = m.page
        g.edition = m.edition
        g.page_count = m.page_count
        g.note = m.note
        if verbose:
            if m.ok:
                print("    → %s：%s（第%s届，页面记 %d 摊）"
                      % (g.name, m.page, m.edition, m.page_count), file=sys.stderr)
                if m.note:
                    print("       %s" % m.note, file=sys.stderr)
            else:
                print("    → %s：%s" % (g.name, m.note), file=sys.stderr)


def print_report(ev: EventData, groups: List[Group]) -> None:
    print("\n%s / %s" % (ev.event.name, ev.event.date), file=sys.stderr)
    if len(groups) > 1:
        print("%-24s %6s %6s %5s  %s" % ("活动", "摊位", "社团", "区块", "页面"), file=sys.stderr)
    for g in groups:
        st = g.stats()
        line = "%-24s %6d %6d %5d" % (g.name, st["spaces"], st["circles"], st["blocks"])
        if len(groups) > 1 or g.page:
            line += "  " + (g.page or "（未匹配到词条）")
        print(line, file=sys.stderr)
        if g.page:
            print("    → %s" % thb_page_url(g.page), file=sys.stderr)
        if g.note:
            print("    · %s" % g.note, file=sys.stderr)
        if g.page and g.page_count and g.page_count != st["spaces"]:
            # 有的页面按「摊位记录数」记，有的按「摊位单位数」记，两者会差在连摊上
            same_as_rows = abs(g.page_count - st["entries"]) <= 2 * max(1, len(st["joints"]))
            print("    ⚠ 页面记载 %d 摊；本次 %d 摊（按摊位记录 %d 条）%s"
                  % (g.page_count, st["spaces"], st["entries"],
                     "，页面像是按记录数统计的" if same_as_rows else "，口径或数据有差异，请核对"),
                  file=sys.stderr)
        for c in g.circles:
            if c.note:
                print("    · %s %s：%s" % (c.booth, c.name, c.note), file=sys.stderr)
        if not g.edition:
            print("    · 未确定「活动届数」，请手工补 |活动届数 = ", file=sys.stderr)
        joints = st["joints"]
        if joints and not getattr(g, "joint_split", 0):
            # 拿现有页面当「答案」：同一摊位号两行 = 合摊，一行 = 只是团名带符号
            rows = thb_page_rows(g.page) if g.page else {}
            annotate_joints(joints, rows)
            print("    · 疑似合摊 %d 处（未自动拆分，按 1 家社团计）：" % len(joints),
                  file=sys.stderr)
            for j in joints[:6]:
                tip = "/".join(x for x in (j.get("reason"), j.get("confidence")) if x)
                print("        %-14s %-22s %s；建议拆为「%s」%s"
                      % (j.get("booth", ""), j.get("name", ""), tip,
                         " + ".join(j.get("parts") or []),
                         "｜" + j["page_hint"] if j.get("page_hint") else ""),
                      file=sys.stderr)
            if len(joints) > 6:
                print("        …共 %d 处，网页版可逐条点「拆分」" % len(joints), file=sys.stderr)
            else:
                print("        逐条确认后可加 --split-booth <摊位号>，或去网页版点「拆分」",
                      file=sys.stderr)
    merged = compute_stats([c for g in groups for c in g.circles])
    if len(groups) > 1:
        print("%-24s %6d %6d %5d  （合计，仅供参考）"
              % ("合计", merged["spaces"], merged["circles"], merged["blocks"]), file=sys.stderr)
    slash = sorted({c.name for g in groups for c in g.circles if "/" in c.name})
    if slash:
        print("提示：%d 个社团名含有 / ，写成 [[%s]] 会被当成子页面，建议核对：%s"
              % (len(slash), slash[0], "、".join(slash[:3])), file=sys.stderr)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _safe_filename(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|]+', "_", s or "").strip(" .")
    return s or "booth"


def run_cli(args: argparse.Namespace) -> int:
    slug = parse_slug(args.target)
    if not slug:
        print("请提供 hamp.ai 展会链接或 slug。", file=sys.stderr)
        return 2

    global RANGE_AS_CONTINUOUS
    if args.no_range:
        RANGE_AS_CONTINUOUS = False

    ev = fetch_event(slug, verbose=True)
    if not args.no_thbwiki:
        print("  查询 THBWiki 词条与届次…", file=sys.stderr)
        apply_thbwiki(ev)

    groups: List[Group] = []
    for g in ev.groups:
        if args.split_joint:
            g.circles, g.joint_split = split_all(g.circles)
        elif args.split_booth:
            # 摊位号自身就带逗号（求-23,24），所以多个用分号隔开
            parts = [x.strip() for x in re.split(r"[;；]", args.split_booth) if x.strip()]
            pick = set(parts)
            keys = {_booth_key(x) for x in pick}
            # 摊位号按官方写法比对；「弾-01」和「弾1」这类差异用归一化钥匙兜住
            hit = {c.booth for c in g.circles
                   if c.booth in pick or _booth_key(c.booth) in keys}
            if hit:
                g.circles = split_selected(g.circles, hit)
                g.joint_split = len(hit)
        circles = sort_circles(g.circles, args.sort, g.blocks)
        if args.exclude:
            pat = re.compile(args.exclude, re.I)
            circles = [c for c in circles if not pat.search(c.name)]
        if not circles:
            continue
        g.circles = circles
        if args.edition:
            g.edition = args.edition
        groups.append(g)

    def wiki_of(circles: List[Circle], edition: str, source: str = "") -> str:
        return build_wikitext(circles, edition=edition, title=args.title,
                              sites=args.sites, empty_site=args.no_site,
                              compact=args.compact,
                              split_booth=args.split_booth_number,
                              source="" if args.no_source else source)

    split = bool(args.split or args.split_dir)
    if split and len(groups) > 1:
        if args.split_dir:
            import os
            os.makedirs(args.split_dir, exist_ok=True)
            for g in groups:
                name = _safe_filename(g.page or g.name) + ".wiki"
                path = os.path.join(args.split_dir, name)
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(wiki_of(g.circles, g.edition, g.source))
                print("已写入 %s" % path, file=sys.stderr)
        else:
            for g in groups:
                head = ("<!-- ===== %s → %s（%d 摊 / %d 社团）===== -->\n"
                        % (g.name, g.page or "未匹配词条",
                           g.stats()["spaces"], g.stats()["circles"]))
                sys.stdout.write(head + wiki_of(g.circles, g.edition, g.source) + "\n")
    else:
        circles = [c for g in groups for c in g.circles]
        edition = groups[0].edition if len(groups) == 1 else (args.edition or "")
        # 合并表对应整场：多个子活动合在一起时，链接只留事件页
        src = groups[0].source if len(groups) == 1 else (groups[0].source or "").split("?")[0]
        wiki = wiki_of(circles, edition, src)
        if args.out:
            with open(args.out, "w", encoding="utf-8", newline="\n") as f:
                f.write(wiki)
            print("已写入 %s" % args.out, file=sys.stderr)
        else:
            sys.stdout.write(wiki)
        if len(groups) > 1:
            print("提示：这是合并后的单张表；要按子活动分别生成，加 --split-dir out",
                  file=sys.stderr)

    if args.csv:
        circles = [c for g in groups for c in g.circles]
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            f.write(to_csv(circles))
        print("已写入 %s" % args.csv, file=sys.stderr)
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as f:
            f.write(to_json(ev))
        print("已写入 %s" % args.json, file=sys.stderr)

    print_report(ev, groups)
    for w in ev.warn:
        print("⚠ " + w, file=sys.stderr)
    return 0


# --------------------------------------------------------------------------
# 本地网页界面
# --------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>hamp → THBWiki</title>
<style>
:root{
  --bg:#f7f8fa; --panel:#fff; --line:#e3e6ec; --text:#1c2024; --dim:#6b7280;
  --accent:#0f766e; --accent-soft:#e6f4f1; --code:#fbfbfd; --warn:#b45309;
  --warn-bg:#fef3c7; --warn-text:#92400e; --th:#fafbfc; --rowline:#f0f2f5;
  --input:#fff; --ghost-bg:#fff; --danger:#b42318; --ok:#047857;
  --jbg:#fffdf7; --jline:#eee6d8; --code-fg:#111;
}
html[data-theme=dark]{
  --bg:#0e1116; --panel:#161b22; --line:#243039; --text:#e6edf3; --dim:#8b949e;
  --accent:#2dd4bf; --accent-soft:#10302c; --code:#0b0f14; --warn:#f0b429;
  --warn-bg:#33260a; --warn-text:#f5c860; --th:#1b2229; --rowline:#212a33;
  --input:#0b0f14; --ghost-bg:#1b2229; --danger:#f87171; --ok:#34d399;
  --jbg:#1a1710; --jline:#37301f; --code-fg:#e6edf3;
}
*{box-sizing:border-box}
html{color-scheme:light}
html[data-theme=dark]{color-scheme:dark}
body{margin:0;background:var(--bg);color:var(--text);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans SC","Microsoft YaHei",sans-serif}
header{padding:16px 24px 13px;border-bottom:1px solid var(--line);background:var(--panel)}
.hrow{display:flex;gap:12px;align-items:flex-start}
h1{margin:0;font-size:17px;font-weight:650;letter-spacing:.2px}
h1 .ai{color:var(--accent)}
.sub{margin-top:4px;color:var(--dim);font-size:12.5px;max-width:860px}
.tools{margin-left:auto;display:flex;gap:10px;flex:0 0 auto;align-items:center;flex-wrap:wrap}
.pick{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--dim);white-space:nowrap}
.pick select{padding:5px 8px;font-size:12px;border-radius:6px;background:var(--input);
  color:var(--text);border:1px solid var(--line);font-family:inherit;cursor:pointer}
.pick select:hover,.pick select:focus{border-color:var(--accent);outline:none}
.wrap{display:flex;gap:16px;padding:16px 24px;align-items:flex-start;flex-wrap:wrap}
@media (min-width:1100px){.wrap{align-items:stretch}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px}
.left{flex:1 1 720px;min-width:420px}
.right{flex:0 1 420px;min-width:320px;display:flex;flex-direction:column}
.right textarea{flex:1}
.bar{display:flex;gap:8px;padding:12px;align-items:center;border-bottom:1px solid var(--line);flex-wrap:wrap}
input[type=text]{flex:1;min-width:220px;padding:8px 11px;border:1px solid var(--line);
  border-radius:7px;font:inherit;background:var(--input);color:var(--text);outline:none}
input[type=text]:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
button{padding:8px 15px;border:1px solid var(--accent);background:var(--accent);color:var(--panel);
  border-radius:7px;font:inherit;cursor:pointer}
button.ghost{background:var(--ghost-bg);color:var(--accent)}
button:disabled{opacity:.55;cursor:default}
.meta{padding:10px 12px;font-size:12.5px;color:var(--dim);border-bottom:1px solid var(--line);display:none}
.meta b{color:var(--text);font-weight:600}
.stats{display:flex;gap:10px;padding:12px}
.stat{flex:1;background:var(--accent-soft);border-radius:8px;padding:10px 12px}
.stat .n{font-size:21px;font-weight:700;color:var(--accent);line-height:1.25}
.stat .k{font-size:11.5px;color:var(--dim)}
.tblwrap{overflow:auto;border-top:1px solid var(--line);max-height:calc(100vh - 330px);min-height:240px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{padding:6px 10px;text-align:left;border-bottom:1px solid var(--rowline);white-space:nowrap}
th{position:sticky;top:0;background:var(--th);font-weight:600;color:var(--dim);z-index:1}
td.booth{font-variant-numeric:tabular-nums;color:var(--accent);font-weight:600}
td.name{white-space:normal;min-width:140px}
td a{color:var(--accent);text-decoration:none}
td a:hover{text-decoration:underline}
textarea{width:100%;height:calc(100vh - 250px);min-height:260px;border:0;border-top:1px solid var(--line);padding:12px;
  font:12.5px/1.65 ui-monospace,SFMono-Regular,Consolas,monospace;background:var(--code);
  resize:vertical;outline:none;border-radius:0 0 10px 10px;color:var(--code-fg)}
.hint{padding:14px;color:var(--dim);font-size:12.5px}
.opts{display:flex;gap:14px;padding:0 12px 12px;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
select{border:1px solid var(--line);border-radius:6px;padding:4px 7px;font:inherit;
  background:var(--input);color:var(--text);max-width:100%}
select.grp{padding:6px 8px;font-size:12.5px;flex:1;min-width:180px}
input.mini{width:84px;min-width:0;flex:0 0 auto;padding:3px 7px;border:1px solid var(--line);
  border-radius:6px;font:inherit;background:var(--input);color:var(--text)}
input.mini:focus{outline:none;border-color:var(--accent)}
.err{color:var(--danger);padding:10px 12px;font-size:12.5px;display:none}
.ok{color:var(--accent)}
.badge{display:inline-block;padding:1px 7px;border-radius:20px;background:var(--accent-soft);
  color:var(--accent);font-size:11.5px;margin-left:6px}
.badge.warn{background:var(--warn-bg);color:var(--warn-text)}
a.badge.link{text-decoration:none;cursor:pointer}
a.badge.link:hover{box-shadow:inset 0 0 0 1px currentColor}
#pageName a{color:var(--accent);text-decoration:none}
#pageName a:hover{text-decoration:underline}
.rowline{display:flex;gap:8px;align-items:center;padding:10px 12px;
  border-bottom:1px solid var(--line);display:none;color:var(--dim);font-size:12.5px}
.jbox{border-bottom:1px solid var(--line);padding:9px 12px 8px;display:none;
  max-height:230px;overflow:auto;background:var(--jbg)}
.jhead{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;color:var(--dim);font-size:12px;margin-bottom:4px}
.jhead b{color:var(--warn-text)}
.jhead select{font-size:11.5px;padding:1px 4px}
.jitem{display:flex;gap:8px;align-items:center;padding:4px 0;border-top:1px dashed var(--jline);font-size:12.5px}
.jitem .b{color:var(--accent);font-weight:600;min-width:76px;font-variant-numeric:tabular-nums}
.jitem .n{flex:1 1 120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jitem .why{color:var(--dim);font-size:11.5px;white-space:nowrap}
.jitem .ev{font-size:11.5px;white-space:nowrap}
.jitem .ev.yes{color:var(--warn-text)}
.jitem .ev.no{color:var(--ok)}
button.tiny{padding:2px 9px;font-size:11.5px;border-radius:6px;flex:0 0 auto;white-space:nowrap}
button.tiny.alt{background:var(--ghost-bg);color:var(--accent)}
footer{padding:10px 24px 22px;color:var(--dim);font-size:12px;display:flex;gap:6px;
  align-items:center;flex-wrap:wrap}
footer a{color:var(--accent);text-decoration:none}
footer a:hover{text-decoration:underline}
footer .sep{opacity:.5}
</style>
</head>
<body>
<header>
  <div class="hrow">
    <div>
      <h1>hamp<span class="ai">.ai</span> → THBWiki <span data-i18n="title.tail">摊位表</span></h1>
      <div class="sub" data-i18n="sub"></div>
    </div>
    <div class="tools">
      <label class="pick"><span data-i18n="pick.lang">语言</span>
        <select id="lang">
          <option value="zh">中文</option>
          <option value="en">English</option>
        </select>
      </label>
      <label class="pick"><span data-i18n="pick.theme">主题</span>
        <select id="theme">
          <option value="auto" data-i18n="theme.auto">跟随浏览器</option>
          <option value="light" data-i18n="theme.light">浅色</option>
          <option value="dark" data-i18n="theme.dark">深色</option>
        </select>
      </label>
    </div>
  </div>
</header>

<div class="wrap">
  <div class="card left">
    <div class="bar">
      <input id="q" type="text" data-i18n-ph="q.ph">
      <button id="go" data-i18n="go">抓取</button>
    </div>
    <div class="opts">
      <label><input id="split" type="checkbox" checked> <span data-i18n="opt.split">按子活动分别生成</span></label>
      <label><span data-i18n="opt.sort">排序</span>
        <select id="sort">
          <option value="auto" selected data-i18n="opt.sort.auto">按区块顺序</option>
          <option value="natural" data-i18n="opt.sort.natural">按摊位号</option>
          <option value="none" data-i18n="opt.sort.none">原始顺序</option>
        </select>
      </label>
      <label><span data-i18n="opt.sites">每社团网站</span>
        <select id="sites">
          <option value="1" data-i18n="opt.sites.1">1 个</option>
          <option value="2" selected data-i18n="opt.sites.2">2 个</option>
          <option value="3" data-i18n="opt.sites.3">3 个</option>
        </select>
      </label>
      <label><input id="nosk" type="checkbox"> <span data-i18n="opt.nosk">只出摊位号与社团</span></label>
      <label data-i18n-title="opt.range.title"><input id="range" type="checkbox" checked> <span data-i18n="opt.range">连号区间算多摊</span></label>
      <label data-i18n-title="opt.splitbn.title"><input id="splitbn" type="checkbox"> <span data-i18n="opt.splitbn">摊位号拆行</span></label>
      <label><input id="compact" type="checkbox"> <span data-i18n="opt.compact">精简</span></label>
      <label><span data-i18n="opt.edition">届数</span> <input id="edition" type="text" class="mini" data-i18n-ph="opt.edition.ph"></label>
    </div>
    <div class="rowline" id="grprow">
      <span data-i18n="opt.event">活动</span>
      <select id="grp" class="grp"></select>
    </div>
    <div class="meta" id="meta"></div>
    <div class="err" id="err"></div>
    <div class="jbox" id="jbox">
      <div class="jhead"><b data-i18n="joint.title">疑似合摊</b><span id="jsum"></span>
        <select id="jf">
          <option value="all" data-i18n="joint.all">全部置信度</option>
          <option value="mid" data-i18n="joint.mid">仅中／高</option>
          <option value="high" data-i18n="joint.high">仅高</option>
        </select>
        <span data-i18n="joint.note">未自动拆分（按 1 家社团计）；核对后点「拆分」才生效</span></div>
      <div id="jlist"></div>
    </div>
    <div class="tblwrap" id="tblwrap" style="display:none">
      <table>
        <thead><tr>
          <th data-i18n="th.booth">摊位号</th><th data-i18n="th.name">社团名</th>
          <th data-i18n="th.pen">笔名</th><th data-i18n="th.block">区块</th>
          <th data-i18n="th.spaces">摊</th><th data-i18n="th.site">官网</th>
        </tr></thead>
        <tbody id="tbody"></tbody>
      </table>
    </div>
    <div class="hint" id="hint" data-i18n="hint">先贴一个 hamp 展会链接，点「抓取」。</div>
  </div>

  <div class="card right">
    <div class="stats">
      <div class="stat"><div class="n" id="s1">0</div><div class="k" data-i18n="stat.spaces">摊位数</div></div>
      <div class="stat"><div class="n" id="s2">0</div><div class="k" data-i18n="stat.circles">社团数</div></div>
      <div class="stat"><div class="n" id="s3">0</div><div class="k" data-i18n="stat.blocks">区块</div></div>
    </div>
    <div class="bar" style="border-top:1px solid var(--line);border-bottom:1px solid var(--line)">
      <span id="pageName" style="color:var(--dim);font-size:12px;overflow:hidden;text-overflow:ellipsis;max-width:210px"></span>
      <button class="ghost" id="copy" style="margin-left:auto" data-i18n="copy">复制</button>
      <button class="ghost" id="dl" data-i18n="dl">下载</button>
    </div>
    <textarea id="code" readonly data-i18n-ph="code.ph"></textarea>
  </div>
</div>

<footer>
  <span id="brand">hamp.ai → THBWiki</span>
  <span class="sep">·</span>
  <span data-i18n="footer.by">作者</span>
  <span>VincentDirac</span>
  <span class="sep">·</span>
  <span id="ver"></span>
  <span class="sep">·</span>
  <span data-i18n="footer.license">MIT License</span>
</footer>

<script>
const VERSION = "__VERSION__";
let DATA = null, CUR = 0, TOKEN = 0;
let SPLITS = {};
const $ = s => document.querySelector(s);

const I18N = {
  zh: {
    "title.tail": "摊位表",
    "sub": "合同展按子活动分别生成，自动匹配 THBWiki 词条与届次；按现行 {{摊位列表}} 模板输出（含官网 / 宣传 / 备注 列）",
    "q.ph": "粘贴 hamp 展会链接，如 https://hamp.ai/event/kyouto2026",
    "go": "抓取", "go.busy": "抓取中…",
    "opt.split": "按子活动分别生成",
    "opt.sort": "排序", "opt.sort.auto": "按区块顺序", "opt.sort.natural": "按摊位号", "opt.sort.none": "原始顺序",
    "opt.sites": "每社团网站", "opt.sites.1": "1 个", "opt.sites.2": "2 个", "opt.sites.3": "3 个",
    "opt.nosk": "只出摊位号与社团",
    "opt.range": "连号区间算多摊",
    "opt.range.title": "源数据里用连字符表示连续摊位时（如 01-04、夢6-7），按实际格数计摊；取消则只用 hamp 记录的摊位数",
    "opt.splitbn": "摊位号拆行",
    "opt.splitbn.title": "默认照抄官方写法（如 文-01,02 或 01-04）；勾选后拆成逐摊一行",
    "opt.compact": "精简",
    "opt.edition": "届数", "opt.edition.ph": "自动",
    "opt.event": "活动",
    "th.booth": "摊位号", "th.name": "社团名", "th.pen": "笔名", "th.block": "区块",
    "th.spaces": "摊", "th.site": "官网",
    "stat.spaces": "摊位数", "stat.circles": "社团数", "stat.blocks": "区块",
    "hint": "先贴一个 hamp 展会链接，点「抓取」。",
    "copy": "复制", "copy.done": "已复制", "dl": "下载", "code.ph": "生成结果会显示在这里",
    "joint.title": "疑似合摊", "joint.all": "全部置信度", "joint.mid": "仅中／高", "joint.high": "仅高",
    "joint.note": "未自动拆分（按 1 家社团计）；核对后点「拆分」才生效",
    "joint.sum": "{n} 处（高 {h} / 中 {m} / 低 {l}）",
    "joint.filtered": "，当前显示 {k} 处",
    "joint.done": "，已拆分 {k}",
    "joint.merged": "（当前是合并视图，请切到具体活动再拆）",
    "joint.split": "拆分", "joint.undo": "撤销",
    "meta.records": "{n} 条摊位记录",
    "meta.edition": "第 {n} 届 · {page}",
    "meta.openPage": "在 THBWiki 打开摊位词条",
    "meta.dup": "同名社团重复占位，故记录数多于社团数",
    "meta.multi": "连摊 {n}",
    "meta.pagecount": "页面目前记载 {a} 摊，本次算出 {b} 摊（差 {d}），建议核对",
    "meta.more": "…共 {n} 条",
    "pick.lang": "语言", "pick.theme": "主题",
    "theme.auto": "跟随浏览器", "theme.light": "浅色", "theme.dark": "深色",
    "theme.title": "主题：跟随浏览器 / 浅色 / 深色",
    "joint.ev.likely": "现有页面此处有 {n} 行，倾向合摊",
    "joint.ev.unlikely": "现有页面此处只有 1 行，可能只是团名带分隔符",
    "jc.high": "高", "jc.mid": "中", "jc.low": "低",
    "jr.fw_amp": "全角 ＆", "jr.amp_spaced": "空格 & 空格", "jr.fw_plus": "全角 ＋",
    "jr.comma_ja": "顿号「、」", "jr.x_space": "空格 x / ×", "jr.vs": "vs（对决）",
    "jr.slash_spaced": "空格斜杠", "jr.fw_comma": "全角逗号 ，", "jr.comma": "半角逗号 ,",
    "jr.amp": "裸 &", "jr.conj": "英文连词 and/or/with", "jr.fw_slash": "全角斜杠 ／",
    "jr.slash": "裸 /", "jr.dot": "间隔号 ・", "jr.to": "と（日文和）",
    "err.fetch": "抓取失败：{msg}", "err.split": "拆分失败：{msg}",
    "footer.by": "作者", "footer.license": "MIT License"
  },
  en: {
    "title.tail": "Booth tables",
    "sub": "Split multi-event conventions by sub-event, auto-match THBWiki pages and edition; output follows the current {{摊位列表}} template (website / promo / note columns)",
    "q.ph": "Paste a hamp event URL, e.g. https://hamp.ai/event/kyouto2026",
    "go": "Fetch", "go.busy": "Fetching…",
    "opt.split": "Split by sub-event",
    "opt.sort": "Sort", "opt.sort.auto": "By block order", "opt.sort.natural": "By booth number", "opt.sort.none": "Source order",
    "opt.sites": "Links per circle", "opt.sites.1": "1", "opt.sites.2": "2", "opt.sites.3": "3",
    "opt.nosk": "Booth number + circle only",
    "opt.range": "Count ranges as spaces",
    "opt.range.title": "When the source writes a range (01-04, 夢6-7), count actual spaces; uncheck to trust hamp's spaceCount",
    "opt.splitbn": "One row per booth",
    "opt.splitbn.title": "Default keeps the official notation (文-01,02 / 01-04); check to split into one row per booth",
    "opt.compact": "Compact",
    "opt.edition": "Edition", "opt.edition.ph": "auto",
    "opt.event": "Event",
    "th.booth": "Booth", "th.name": "Circle", "th.pen": "Pen name", "th.block": "Block",
    "th.spaces": "Sp.", "th.site": "Website",
    "stat.spaces": "Booths", "stat.circles": "Circles", "stat.blocks": "Blocks",
    "hint": "Paste a hamp event URL and hit Fetch.",
    "copy": "Copy", "copy.done": "Copied", "dl": "Download", "code.ph": "Generated wikitext shows here",
    "joint.title": "Possible joint booths", "joint.all": "All", "joint.mid": "Medium+", "joint.high": "High only",
    "joint.note": "Never auto-split (counted as one circle); click Split after checking",
    "joint.sum": "{n} found (high {h} / med {m} / low {l})",
    "joint.filtered": ", showing {k}",
    "joint.done": ", {k} split",
    "joint.merged": " (merged view — switch to a sub-event to split)",
    "joint.split": "Split", "joint.undo": "Undo",
    "meta.records": "{n} booth rows",
    "meta.edition": "Edition {n} · {page}",
    "meta.openPage": "Open booth page on THBWiki",
    "meta.dup": "Duplicate circle names occupy several booths, so rows > circles",
    "meta.multi": "multi-space {n}",
    "meta.pagecount": "The page currently says {a} booths, this run computes {b} (diff {d}) — please verify",
    "meta.more": "…{n} total",
    "pick.lang": "Language", "pick.theme": "Theme",
    "theme.auto": "System", "theme.light": "Light", "theme.dark": "Dark",
    "theme.title": "Theme: System / Light / Dark",
    "joint.ev.likely": "Existing page has {n} rows here — likely a joint booth",
    "joint.ev.unlikely": "Existing page has only 1 row here — may just be a name containing this separator",
    "jc.high": "High", "jc.mid": "Medium", "jc.low": "Low",
    "jr.fw_amp": "Full-width ＆", "jr.amp_spaced": "Spaced &", "jr.fw_plus": "Full-width ＋",
    "jr.comma_ja": "Ideographic comma 、", "jr.x_space": "Spaced x / ×", "jr.vs": "vs",
    "jr.slash_spaced": "Spaced slash", "jr.fw_comma": "Full-width comma ，", "jr.comma": "Comma ,",
    "jr.amp": "Bare &", "jr.conj": "and / or / with", "jr.fw_slash": "Full-width slash ／",
    "jr.slash": "Bare /", "jr.dot": "Middle dot ・", "jr.to": "と (Japanese “and”)",
    "err.fetch": "Fetch failed: {msg}", "err.split": "Split failed: {msg}",
    "footer.by": "by", "footer.license": "MIT License"
  }
};

let LANG = localStorage.getItem('lang') || ((navigator.language || 'zh').toLowerCase().indexOf('zh') === 0 ? 'zh' : 'en');

function t(k, vars){
  let s = (I18N[LANG] && I18N[LANG][k]) || I18N.zh[k] || k;
  if(vars) Object.keys(vars).forEach(n => { s = s.split('{' + n + '}').join(vars[n]); });
  return s;
}

function applyLang(){
  document.documentElement.lang = LANG === 'zh' ? 'zh-CN' : 'en';
  document.querySelectorAll('[data-i18n]').forEach(el => { el.textContent = t(el.getAttribute('data-i18n')); });
  document.querySelectorAll('[data-i18n-ph]').forEach(el => { el.placeholder = t(el.getAttribute('data-i18n-ph')); });
  document.querySelectorAll('[data-i18n-title]').forEach(el => { el.title = t(el.getAttribute('data-i18n-title')); });
  $('#lang').value = LANG;
  $('#theme').title = t('theme.title');
  if(DATA) { buildGroupSelect(); render(); }
}

// 主题三态：auto（跟随浏览器）/ light / dark，默认 auto
const THEME_KEY = 'themePref';
const DARK_MQ = matchMedia('(prefers-color-scheme: dark)');
function themePref(){
  const v = localStorage.getItem(THEME_KEY);
  return (v === 'light' || v === 'dark') ? v : 'auto';
}
function applyTheme(pref){
  if(pref !== 'light' && pref !== 'dark') pref = 'auto';
  const mode = pref === 'auto' ? (DARK_MQ.matches ? 'dark' : 'light') : pref;
  document.documentElement.dataset.theme = mode;
  $('#theme').value = pref;
  $('#theme').title = t('theme.title');
}
$('#lang').onchange = (e) => { LANG = e.target.value === 'en' ? 'en' : 'zh'; localStorage.setItem('lang', LANG); applyLang(); };
$('#theme').onchange = (e) => { localStorage.setItem(THEME_KEY, e.target.value); applyTheme(e.target.value); };
if(DARK_MQ.addEventListener) DARK_MQ.addEventListener('change', () => { if(themePref() === 'auto') applyTheme('auto'); });
else if(DARK_MQ.addListener) DARK_MQ.addListener(() => { if(themePref() === 'auto') applyTheme('auto'); });
applyTheme(themePref());
applyLang();

function list(){
  if(!DATA) return [];
  if(DATA.groups.length > 1) return $('#split').checked ? DATA.groups : [DATA.merged];
  return DATA.groups;
}
function cur(){ const L = list(); return L[Math.min(CUR, L.length-1)]; }

async function run(){
  const q = $('#q').value.trim();
  if(!q) return;
  $('#go').disabled = true; $('#go').textContent = t('go.busy');
  $('#err').style.display='none';
  try{
    const url = '/api/fetch?q=' + encodeURIComponent(q)
      + '&sort=' + $('#sort').value
      + '&sites=' + $('#sites').value
      + '&compact=' + ($('#compact').checked ? '1' : '0')
      + '&nosk=' + ($('#nosk').checked ? '1' : '0')
      + '&split=' + ($('#split').checked ? '1' : '0')
      + '&range=' + ($('#range').checked ? '1' : '0')
      + '&splitbn=' + ($('#splitbn').checked ? '1' : '0')
      + '&edition=' + encodeURIComponent($('#edition').value);
    const r = await fetch(url);
    const d = await r.json();
    if(!r.ok || d.error) throw new Error(d.error || ('HTTP ' + r.status));
    DATA = d; CUR = 0; TOKEN = d.token; SPLITS = {};
    buildGroupSelect();
    render();
  }catch(e){
    $('#err').textContent = t('err.fetch', {msg: e.message});
    $('#err').style.display = 'block';
  }finally{
    $('#go').disabled = false; $('#go').textContent = t('go');
  }
}

function pageUrl(p){ return 'https://thwiki.cc/' + String(p || '').split('/').map(encodeURIComponent).join('/'); }

function buildGroupSelect(){
  const L = list(), sel = $('#grp');
  sel.innerHTML = L.map((g, i) =>
    '<option value="' + i + '">' + esc(g.name) + '（' + g.stats.spaces + ' / ' + g.stats.circles + '）'
    + (g.page ? '　→ ' + esc(g.page) : '') + '</option>'
  ).join('');
  $('#grprow').style.display = L.length > 1 ? 'flex' : 'none';
}

function render(){
  const g = cur();
  if(!g) return;
  $('#s1').textContent = g.stats.spaces;
  $('#s2').textContent = g.stats.circles;
  $('#s3').textContent = g.stats.blocks;
  const pn = $('#pageName');
  if(g.page){
    const u = pageUrl(g.page), tip = esc(t('meta.openPage'));
    pn.innerHTML = '<a href="' + esc(u) + '" target="_blank" rel="noopener" title="' + tip + '">'
      + esc(g.page) + ' ↗</a>';
  }else pn.textContent = '';

  const m = $('#meta');
  m.style.display = 'block';
  let html = '<b>' + esc(DATA.event.name) + '</b>'
    + (DATA.event.date ? '　' + esc(DATA.event.date) : '')
    + (DATA.event.venue ? '　' + esc(DATA.event.venue) : '')
    + '　<span class="badge">' + esc(g.name) + '</span>'
    + '　<span class="badge">' + t('meta.records', {n: g.circles.length}) + '</span>';
  if(g.page) html += '　<a class="badge link" href="' + esc(pageUrl(g.page)) + '" target="_blank" rel="noopener" title="'
    + esc(t('meta.openPage')) + '">' + t('meta.edition', {n: esc(g.edition || '?'), page: esc(g.page)}) + ' ↗</a>';
  if(g.note) html += '<div style="margin-top:6px;color:var(--warn)">' + esc(g.note) + '</div>';
  if(g.stats.entries !== g.stats.circles)
    html += '　<span style="color:var(--dim)">' + t('meta.dup') + '</span>';
  if(g.stats.multi_space_circles)
    html += '　<span class="badge">' + t('meta.multi', {n: g.stats.multi_space_circles}) + '</span>';
  if(g.page && g.pageCount && g.pageCount !== g.stats.spaces)
    html += '<div style="margin-top:6px;color:var(--warn)">'
      + t('meta.pagecount', {a: g.pageCount, b: g.stats.spaces,
          d: (g.stats.spaces - g.pageCount > 0 ? '+' : '') + (g.stats.spaces - g.pageCount)}) + '</div>';
  const notes = g.circles.filter(c => c.note);
  if(notes.length)
    html += '<div style="margin-top:6px;color:var(--warn)">'
      + notes.slice(0,4).map(c => esc(c.booth + ' ' + c.name + '：' + c.note)).join('<br>')
      + (notes.length > 4 ? '<br>' + t('meta.more', {n: notes.length}) : '') + '</div>';
  if(DATA.warn && DATA.warn.length)
    html += '<div style="margin-top:6px;color:var(--warn)">' + DATA.warn.map(esc).join('<br>') + '</div>';
  m.innerHTML = html;

  $('#tblwrap').style.display = 'block';
  $('#hint').style.display = 'none';
  $('#tbody').innerHTML = g.circles.map(c => {
    const site = c.site
      ? '<a href="' + esc(c.site.url) + '" target="_blank" rel="noreferrer">' + esc(c.site.label) + '</a>'
      : '<span style="color:var(--dim)">—</span>';
    return '<tr><td class="booth">' + esc(c.booth) + '</td>'
      + '<td class="name">' + esc(c.name) + '</td>'
      + '<td>' + esc(c.pen) + '</td>'
      + '<td>' + esc(c.block) + '</td>'
      + '<td>' + c.spaces + '</td>'
      + '<td>' + site + '</td></tr>';
  }).join('');

  $('#code').value = g.wikitext;
  renderJoints(g);
}

const RANK = {high: 3, mid: 2, low: 1};
function jconf(j){ return j.conf_key || ''; }
function jreason(j){ const k = 'jr.' + (j.reason_key || ''); const s = j.reason_key ? t(k) : ''; return (s && s !== k) ? s : (j.reason || ''); }
function jlikely(j){ return j.verdict === 'likely'; }

function renderJoints(g){
  const all = (g.joints || []).slice().sort((a, b) => (RANK[jconf(b)] || 0) - (RANK[jconf(a)] || 0));
  const box = $('#jbox');
  if(!all.length){ box.style.display = 'none'; return; }
  box.style.display = 'block';
  const cnt = {h: 0, m: 0, l: 0};
  all.forEach(j => { if(jconf(j) === 'high') cnt.h++; else if(jconf(j) === 'mid') cnt.m++; else cnt.l++; });
  const min = $('#jf').value;
  const js = all.filter(j => min === 'all' || (min === 'mid' ? (RANK[jconf(j)] || 0) >= 2 : (RANK[jconf(j)] || 0) >= 3));
  const done = all.filter(j => j.split).length;
  const merged = (DATA.groups.length > 1 && $('#split').checked === false);
  let sum = t('joint.sum', {n: all.length, h: cnt.h, m: cnt.m, l: cnt.l});
  if(js.length !== all.length) sum += t('joint.filtered', {k: js.length});
  if(done) sum += t('joint.done', {k: done});
  if(merged) sum += t('joint.merged');
  $('#jsum').textContent = sum;
  $('#jlist').innerHTML = js.map(j => {
    let evTxt = '';
    if(j.page_rows >= 2) evTxt = t('joint.ev.likely', {n: j.page_rows});
    else if(j.page_rows === 1) evTxt = t('joint.ev.unlikely');
    else if(j.page_hint) evTxt = j.page_hint;
    const ev = evTxt
      ? '<span class="ev ' + (j.verdict === 'likely' ? 'yes' : (j.verdict === 'unlikely' ? 'no' : ''))
        + '">' + esc(evTxt) + '</span>' : '';
    let btn = '';
    if(!merged){
      btn = j.split
        ? '<button class="tiny alt" data-act="undo" data-b="' + esc(j.booth) + '">' + t('joint.undo') + '</button>'
        : '<button class="tiny" data-act="split" data-b="' + esc(j.booth) + '">' + t('joint.split') + '</button>';
    }
    return '<div class="jitem"><span class="b">' + esc(j.booth) + '</span>'
      + '<span class="n" title="' + esc(j.name) + '">' + esc(j.name) + '</span>'
      + '<span class="why">' + esc(jreason(j)) + ' · ' + esc(t('jc.' + jconf(j))) + '</span>'
      + ev + btn + '</div>';
  }).join('');
}

async function pushSplits(){
  const r = await fetch('/api/split', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({token: TOKEN, splits: SPLITS})
  });
  const d = await r.json();
  if(!r.ok || d.error) throw new Error(d.error || ('HTTP ' + r.status));
  DATA.groups = d.groups; DATA.merged = d.merged;
  buildGroupSelect();
  render();
}

function toggleSplit(gname, booth, on){
  const arr = SPLITS[gname] || (SPLITS[gname] = []);
  const i = arr.indexOf(booth);
  if(on && i < 0) arr.push(booth);
  if(!on && i >= 0) arr.splice(i, 1);
  if(!arr.length) delete SPLITS[gname];
  pushSplits().catch(e => {
    $('#err').textContent = t('err.split', {msg: e.message});
    $('#err').style.display = 'block';
  });
}

function esc(s){
  return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

$('#go').onclick = run;
$('#q').addEventListener('keydown', e => { if(e.key === 'Enter') run(); });
$('#grp').addEventListener('change', e => { CUR = +e.target.value; render(); });
$('#jf').addEventListener('change', () => { const g = cur(); if(g) renderJoints(g); });

const preset = new URLSearchParams(location.search).get('q');
if(preset){ $('#q').value = preset; run(); }
['#sort','#sites','#nosk','#compact','#edition','#range','#splitbn'].forEach(s => {
  document.querySelector(s).addEventListener('change', () => { if(DATA) run(); });
});
$('#jlist').addEventListener('click', e => {
  const b = e.target.closest('button[data-act]');
  if(!b) return;
  const g = cur(); if(!g) return;
  toggleSplit(g.name, b.getAttribute('data-b'), b.getAttribute('data-act') === 'split');
});
$('#split').addEventListener('change', () => { if(DATA){ CUR = 0; buildGroupSelect(); render(); } });
$('#copy').onclick = async () => {
  if(!DATA) return;
  try{ await navigator.clipboard.writeText($('#code').value); $('#copy').textContent = t('copy.done'); }
  catch(e){ $('#code').select(); document.execCommand('copy'); $('#copy').textContent = t('copy.done'); }
  setTimeout(() => $('#copy').textContent = t('copy'), 1400);
};
$('#dl').onclick = () => {
  const g = cur(); if(!g) return;
  const blob = new Blob([g.wikitext], {type:'text/plain;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = (g.page || g.name || 'booth').replace(/[\\/:*?"<>|]/g, '_') + '.wiki';
  a.click();
  URL.revokeObjectURL(a.href);
};
$('#ver').textContent = 'v' + VERSION;
</script>
</body>
</html>
"""


def _page_rows(g: Group) -> Dict[str, List[str]]:
    """每个组只读一次现有页面（用「页面怎么写的」当合摊旁证）。"""
    if not g.rows_loaded:
        g.page_rows = thb_page_rows(g.page) if g.page else {}
        g.rows_loaded = True
    return g.page_rows


def _group_payload(g: Group, args: Dict[str, Any],
                   split_booths: Optional[List[str]] = None) -> Dict[str, Any]:
    splits = set(split_booths or [])
    circles = split_selected(g.circles, splits) if splits else list(g.circles)
    circles = sort_circles(circles, args.get("sort", "auto"), g.blocks)
    edition = args.get("edition") or g.edition
    wiki = build_wikitext(circles, edition=edition, sites=args.get("sites", 2),
                          empty_site=args.get("nosk", False),
                          compact=args.get("compact", False),
                          split_booth=args.get("splitbn", False),
                          source=g.source)

    # 候选清单始终基于「未拆分」的原始名单，点一次拆分不会让列表跳动
    joints: List[Dict[str, Any]] = []
    for c in sort_circles(g.circles, args.get("sort", "auto"), g.blocks):
        h = joint_hint(c.name)
        if not h:
            continue
        joints.append({
            "booth": c.booth,
            "name": c.name,
            "spaces": c.spaces or booth_span(c.booth),
            "parts": h["parts"],
            "reason": h["reason"],
            "reason_key": h.get("reason_key", ""),
            "confidence": h["confidence"],
            "conf_key": h.get("conf_key", ""),
            "split": c.booth in splits,
        })
    if joints:
        annotate_joints(joints, _page_rows(g))

    return {
        "name": g.name,
        "slug": g.slug,
        "page": g.page,
        "edition": edition,
        "pageCount": g.page_count,
        "note": g.note,
        "stats": compute_stats(circles),
        "joints": joints,
        "wikitext": wiki,
        "circles": [{
            "booth": c.booth,
            "name": c.name,
            "pen": c.pen,
            "block": c.block,
            "spaces": c.spaces or booth_span(c.booth),
            "note": c.note,
            "site": (lambda L: {"url": L[0][0], "label": L[0][1]} if L else None)(c.links(1)),
        } for c in circles],
    }


def _render_all(groups: List[Group], args: Dict[str, Any],
                splits: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    """把「哪些摊位已确认拆分」应用到全部分组，一并重算（含合并表）。"""
    splits = splits or {}
    payloads = [_group_payload(g, args, splits.get(g.name, [])) for g in groups]

    merged: List[Circle] = []
    for g in groups:
        cs = split_selected(g.circles, set(splits.get(g.name, []))) if splits.get(g.name) else g.circles
        merged.extend(cs)
    merged_payload = _group_payload(
        Group(name="全部（合并）", circles=merged,
              edition=(groups[0].edition if len(groups) == 1 else ""),
              # 合并表对应整场，链接去掉 ?subEvent 只留事件页
              source=((groups[0].source or "").split("?")[0] if groups else "")), args)
    return {"groups": payloads, "merged": merged_payload}


# 最近一次抓取的结果缓存：网页上点「拆分」时不必重新抓 hamp
_LAST: Dict[str, Any] = {"groups": [], "opts": {}, "token": 0}


class Handler(BaseHTTPRequestHandler):
    server_version = "hamp2thb"
    def log_message(self, fmt, *args):  # 静音默认日志
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send(200, PAGE.replace("__VERSION__", __version__).encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        if parsed.path == "/api/fetch":
            qs = urllib.parse.parse_qs(parsed.query)
            target = (qs.get("q") or [""])[0]
            opts = {
                "sort": (qs.get("sort") or ["auto"])[0],
                "sites": int((qs.get("sites") or ["2"])[0] or 2),
                "compact": (qs.get("compact") or ["0"])[0] == "1",
                "nosk": (qs.get("nosk") or ["0"])[0] == "1",
                "splitbn": (qs.get("splitbn") or ["0"])[0] == "1",
                "edition": (qs.get("edition") or [""])[0],
                "no_range": (qs.get("range") or ["1"])[0] == "0",
            }
            try:
                global RANGE_AS_CONTINUOUS
                RANGE_AS_CONTINUOUS = not opts["no_range"]
                slug = parse_slug(target)
                if not slug:
                    raise HampError("请填写 hamp 展会链接或 slug")
                ev = fetch_event(slug, verbose=False)
                apply_thbwiki(ev, verbose=False)

                groups = [g for g in ev.groups if g.circles]
                _LAST["groups"] = groups
                _LAST["opts"] = opts
                _LAST["token"] += 1
                body = _render_all(groups, opts, {})
                payload = {"event": ev.event.__dict__, "warn": ev.warn,
                           "token": _LAST["token"], **body}
                self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            except Exception as e:
                self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/split":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        try:
            size = int(self.headers.get("Content-Length") or 0)
            req = json.loads((self.rfile.read(size) or b"{}").decode("utf-8") or "{}")
            if int(req.get("token") or 0) != _LAST["token"] or not _LAST["groups"]:
                raise ValueError("会话已失效，请重新抓取")
            splits = req.get("splits") or {}
            if not isinstance(splits, dict):
                raise ValueError("splits 格式不正确")
            splits = {k: [str(x) for x in (v or [])] for k, v in splits.items()}
            body = _render_all(_LAST["groups"], _LAST["opts"], splits)
            payload = {"token": _LAST["token"], **body}
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        except Exception as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")


def _running_at(url: str) -> bool:
    """探测这个地址上是不是本工具（用来实现「重复双击 = 再开一次浏览器」）。"""
    try:
        with urllib.request.urlopen(url, timeout=1.5) as r:
            return b"hamp" in (r.read(4000) or b"")
    except Exception:
        return False


def run_server(port: int, open_browser: bool) -> int:
    url = "http://127.0.0.1:%d/" % port
    # 先探测：已经开着一个窗口时，直接把浏览器指过去，不再抢占端口
    if _running_at(url):
        if open_browser:
            webbrowser.open(url)
        print("已经在运行：%s （已重新打开浏览器；关掉原来那个黑窗口即可停止）" % url,
              file=sys.stderr)
        return 0

    class _Server(ThreadingHTTPServer):
        # Windows 上 SO_REUSEADDR 会让第二个进程「抢」同一端口而不是报错，
        # 这样第二个窗口会假装启动成功却收不到请求，所以关掉它。
        allow_reuse_address = False

    try:
        srv = _Server(("127.0.0.1", port), Handler)
    except OSError:
        cmd = "hamp2thb.exe" if _is_frozen() else "python hamp2thb.py"
        print("端口 %d 被别的程序占用。换个端口：%s --serve --port 8770" % (port, cmd),
              file=sys.stderr)
        return 2
    print("服务已启动：%s  （Ctrl+C 结束）" % url, flush=True)
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()
    return 0


# --------------------------------------------------------------------------

def _is_frozen() -> bool:
    """是否运行在 PyInstaller 打出的 exe 里。"""
    return bool(getattr(sys, "frozen", False))


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")   # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", newline="\n")   # type: ignore[attr-defined]
    except Exception:
        pass

    p = argparse.ArgumentParser(
        prog="hamp2thb",
        description="抓取 hamp.ai 展会摊位并转换为 THBWiki 现行摊位表模板",
        epilog="作者：%s  ·  许可：MIT  ·  版本：%s" % (__author__, __version__))
    p.add_argument("--version", action="version",
                   version="hamp2thb %s  by %s" % (__version__, __author__))
    p.add_argument("target", nargs="?", help="hamp 展会链接或 slug，如 kyouto2026")
    p.add_argument("-o", "--out", help="把 wikitext 写入文件（默认打印到标准输出）")
    p.add_argument("--split", action="store_true",
                   help="按子活动分别输出（合同展用），各段之间以注释分隔")
    p.add_argument("--split-dir", default="",
                   help="按子活动分别写成多个文件，文件名用 THBWiki 页面名")
    p.add_argument("--csv", help="同时导出 CSV")
    p.add_argument("--json", help="同时导出 JSON")
    p.add_argument("--sort", choices=["auto", "natural", "block", "none"], default="auto",
                   help="排序：auto=区块顺序（默认，与现有摊位页一致）/ natural=按摊位号 / none=原始")
    p.add_argument("--sites", type=int, default=2,
                   help="每条最多填几个官网链接（默认 2，按 官网>Pixiv>Twitter/X 排序；0=不限）")
    p.add_argument("--title", default="", help="填写 |标题 = （默认不输出，即「摊位信息」）")
    p.add_argument("--compact", action="store_true",
                   help="省略空的 官网/宣传/备注 行，代码更短（拆分合摊时备注里有内容，会保留）")
    p.add_argument("--edition", default="",
                   help="手工指定「活动届数」，会覆盖自动匹配结果")
    p.add_argument("--no-thbwiki", action="store_true",
                   help="不查询 THBWiki（离线或不想联网时用）")
    p.add_argument("--no-source", action="store_true",
                   help="不输出「摊位列表参考来源：」那一行（默认会写 hamp 页面链接）")
    p.add_argument("--no-range", action="store_true",
                   help="不把 01-04、夢6-7 这类连号区间展开成连续摊位（按 hamp 的 spaceCount 计）")
    p.add_argument("--split-booth-number", action="store_true",
                   help="把 文-01,02 写成 文-01<br />文-02 两行（默认照抄官方写法，不拆）")
    p.add_argument("--split-joint", action="store_true",
                   help="把所有疑似合摊都自动拆成两行（不推荐：团名里的 & / × 会被误拆，"
                        "建议改用 --split-booth 逐条确认）")
    p.add_argument("--split-booth", default="",
                   help="只拆分指定摊位号，多个用分号隔开，如 '求-23,24;封-26'"
                        "（摊位号本身带逗号，所以不用逗号分隔）")
    p.add_argument("--exclude", default="", help="正则：排除社团名匹配的条目，如 '事務局|準備会'")
    p.add_argument("--no-site", action="store_true", help="不输出官网字段")
    p.add_argument("--serve", action="store_true", help="启动本地网页界面")
    p.add_argument("--port", type=int, default=8765, help="网页端口（默认 8765）")
    p.add_argument("--no-browser", action="store_true", help="启动网页时不自动打开浏览器")

    args = p.parse_args(argv)

    # 打包成 exe 后直接双击（没有任何参数）默认打开网页界面；脚本模式仍打印帮助
    if args.serve or (not args.target and _is_frozen()):
        return run_server(args.port, not args.no_browser)
    if not args.target:
        p.print_help()
        return 2
    try:
        return run_cli(args)
    except HampError as e:
        print("错误：%s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    _code = main()
    # exe 双击启动失败（如端口被占）时停一下，别让黑窗口一闪而过
    if _is_frozen() and not sys.argv[1:] and _code not in (0,):
        try:
            input("\n按回车键退出…")
        except Exception:
            pass
    sys.exit(_code)
