"""雪球抓取：拿 xq_a_token -> 调 JSON 接口；并提取/下载帖子图片。

2026-12-25 修复（12-24 起连续 failure，手动触发也失败）：
  根因 = 雪球把风控从 WAF JS 挑战升级为**腾讯云 EdgeOne 验证码**
  （`Security Verification` 页 + TEOCaptchaWidget.js，需勾选复选框后写入
  `EO-Bot-Captcha-Token` 才跳转）。GitHub Actions 的 Azure IP 被强制挑战，
  **Playwright 浏览器通道也无法通过**；纯 HTTP 即使在本地也被拦。
  唯一实测可行出口 = 自建 CF 代理（proxy.hellohopo.dpdns.org，数据中心 IP
  未被 EdgeOne 挑战）→ 通道顺序改为：代理 -> 直连 -> 浏览器。
  ⚠️ 代理响应的 Set-Cookie domain=.xueqiu.com 与代理域名不匹配，requests
  的 cookie jar 不会保存 -> 必须从响应头正则手动解析 xq_a_token。
  ⚠️ 接口 query 必须编码进代理的 url= 参数（不能再走 requests 的 params，
  否则参数会拼到代理域名上被丢弃）。

历史（2026-10-23）：裸域 xueqiu.com 曾挂 WAF 挑战，当时改用 www + 纯 HTTP
  绕过；EdgeOne 上线后该路径失效，直连通道保留作本地/放行时的兜底。
  匿名 `page>=2` 恒 400「请登录雪球查看更多内容」，故只取第 1 页；
  请求间加 gap 规避 400「访问频率太快了」。
  ⚠️ 2026-12-25 起匿名可见条数从 20 收紧到 8（count=8）。
"""
import base64
import os
import re
import time
import urllib.parse
from io import BytesIO

import requests
from PIL import Image
from playwright.sync_api import sync_playwright

# ⚠️ 必须是 www 子域：裸域 xueqiu.com 会返回挑战页，纯 HTTP 拿不到 token
BASE = "https://www.xueqiu.com"

# 自建 CF 代理（雪球 EdgeOne 验证码绕行的唯一实测可行出口）。
# 置空字符串可禁用代理通道（如未来雪球放开风控）。
PROXY_BASE = os.getenv("XUEQIU_PROXY", "https://proxy.hellohopo.dpdns.org/?url=")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

IMG_HEADERS = {"User-Agent": UA, "Referer": "https://xueqiu.com/"}

# 匿名态只允许翻到第 1 页（page>=2 恒 400「请登录雪球查看更多内容」）
MAX_ANON_PAGES = 1
# 同一会话连续请求的最小间隔，规避 400「访问频率太快了，请休息下」
REQ_GAP = 1.8


class ScrapeError(RuntimeError):
    """抓取失败（区别于「抓取成功但该用户没发帖」）。"""


def _apply_stealth(page):
    page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        try { Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3] }); } catch(e){}
        try { Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN','zh'] }); } catch(e){}
    """)


def clean_text(html):
    t = re.sub(r"<[^>]+>", "", html or "")
    t = (t.replace("&nbsp;", " ").replace("&amp;", "&")
           .replace("&gt;", ">").replace("&lt;", "<"))
    return t.strip()


def download_image_b64(url, max_px=1024, quality=80):
    """下载雪球图片（带 Referer 规避防盗链），压缩后返回 base64；失败返回 None。

    图片 CDN（xq.imggt.com 等）不在 EdgeOne 验证范围，保持直连。
    """
    try:
        r = requests.get(url, headers=IMG_HEADERS, timeout=20)
        if r.status_code != 200 or not r.content:
            return None
        img = Image.open(BytesIO(r.content)).convert("RGB")
        img.thumbnail((max_px, max_px))
        buf = BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception as e:
        print("[scraper] 图片下载/压缩失败:", e)
        return None


def _extract_pics(po):
    pics = []
    for p in (po.get("pics") or []):
        if isinstance(p, dict):
            u = p.get("original") or p.get("middle") or p.get("small")
        elif isinstance(p, str):
            u = p
        else:
            continue
        if u:
            pics.append(u)
    return pics


# ---------------------------------------------------------------- 公共

def _new_session():
    s = requests.Session()
    s.trust_env = False          # CI 无需代理；本地可避开系统代理干扰
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    return s


def _api_headers(user_id, extra=None):
    return {"Referer": f"{BASE}/u/{user_id}",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
            **(extra or {})}


def _is_verify_page(text):
    """腾讯云 EdgeOne 验证码页特征（12-24 起的挑战形态）。"""
    return "Security Verification" in (text or "")[:500] \
        or "TEOCaptchaWidget" in (text or "")[:2000]


def _parse_token(set_cookie):
    """从 Set-Cookie 响应头手动提取 xq_a_token（代理场景 cookie jar 不生效）。"""
    m = re.search(r"xq_a_token=([^;,\s]+)", set_cookie or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------- 通道1：自建代理

def _via_proxy(url):
    """把目标 URL 编码进代理的 url= 参数。

    ⚠️ 必须用 safe="" 让 ? & = 全部编码，否则目标 query 会拼到代理域名上被丢弃；
    ⚠️ 走代理时禁止再用 requests 的 params=（同样会拼错位置）。
    """
    return PROXY_BASE + urllib.parse.quote(url, safe="")


def _proxy_get_token():
    """经自建代理打 www 首页拿匿名 xq_a_token；失败抛 ScrapeError（重试 1 次）。"""
    s = _new_session()
    last = ""
    for attempt in (1, 2):
        try:
            r = s.get(_via_proxy(BASE + "/"), timeout=30)
            if r.status_code == 200:
                tok = _parse_token(r.headers.get("set-cookie"))
                if tok:
                    return s, tok
                last = (f"响应无 xq_a_token（len={len(r.content)}, "
                        f"验证页={_is_verify_page(r.text)}）")
            else:
                last = f"HTTP {r.status_code}"
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
        if attempt < 2:
            time.sleep(2)
    raise ScrapeError(f"代理取 token 失败: {last}")


def _timeline_proxy(sess, tok, user_id, pages):
    """代理通道调接口。返回 (posts, first_status)。

    first_status 仅记录第 1 页，用于区分「失败」与「抓取成功但真没帖」。
    """
    out, first_status = [], None
    pages = max(1, min(pages, MAX_ANON_PAGES))
    for pg in range(1, pages + 1):
        if pg > 1:
            time.sleep(REQ_GAP)
        target = (f"{BASE}/statuses/user_timeline.json?"
                  f"user_id={user_id}&page={pg}&num=20&type=status&method=forUM")
        r, err = None, ""
        for attempt in (1, 2):          # 代理偶发 522/超时，重试 1 次
            try:
                r = sess.get(_via_proxy(target),
                             headers=_api_headers(user_id, {"Cookie": f"xq_a_token={tok}"}),
                             timeout=30)
                if r.status_code == 200:
                    err = ""
                    break
                err = f"HTTP {r.status_code}"
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                r = None
            if attempt < 2:
                time.sleep(2)
        if pg == 1:
            first_status = r.status_code if r is not None else 0
        if r is None or r.status_code != 200:
            print(f"[scraper] 代理第 {pg} 页失败（{err}），停止翻页")
            break
        try:
            out.extend((r.json() or {}).get("statuses") or [])
        except Exception as e:
            print(f"[scraper] 代理第 {pg} 页 JSON 解析失败: {e}")
            break
    return out, first_status


# ---------------------------------------------------------------- 通道2：直连

def _direct_get_token():
    """直连 www 首页拿 token（本地可用；CI 的 Azure IP 会被 EdgeOne 挑战拦下）。"""
    s = _new_session()
    r = s.get(BASE + "/", timeout=25)
    if r.status_code != 200:
        raise ScrapeError(f"直连首页 HTTP {r.status_code}")
    tok = s.cookies.get("xq_a_token")
    if not tok:
        raise ScrapeError(f"直连首页未下发 token（waf挑战={'_waf_' in r.text[:400]}, "
                          f"edgeone验证码={_is_verify_page(r.text)}）")
    return s, tok


def _timeline_direct(sess, user_id, pages):
    """直连通道调接口。返回 (posts, first_status)。"""
    out, first_status = [], None
    pages = max(1, min(pages, MAX_ANON_PAGES))
    for pg in range(1, pages + 1):
        if pg > 1:
            time.sleep(REQ_GAP)
        r = sess.get(f"{BASE}/statuses/user_timeline.json",
                     params={"user_id": user_id, "page": pg, "num": 20,
                             "type": "status", "method": "forUM"},
                     headers=_api_headers(user_id),
                     timeout=30)
        if pg == 1:
            first_status = r.status_code
        if r.status_code != 200:
            print(f"[scraper] 直连第 {pg} 页 HTTP {r.status_code}，停止翻页")
            break
        try:
            out.extend((r.json() or {}).get("statuses") or [])
        except Exception as e:
            print(f"[scraper] 直连第 {pg} 页 JSON 解析失败: {e}")
            break
    return out, first_status


# ---------------------------------------------------------------- 通道3：Playwright

def _timeline_browser(user_id, pages, headless, timeout):
    """Playwright 兜底：打 www（避开裸域挑战），轮询等待 xq_a_token 最多 20s。

    ⚠️ EdgeOne 上线后 CI 上此通道也无法通过（Azure IP 被强制验证码），
    保留用于本地调试与未来风控放行的场景。
    """
    out = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, timeout=30000)
        try:
            ctx = browser.new_context(user_agent=UA, locale="zh-CN",
                                      viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            _apply_stealth(page)
            page.goto(BASE + "/", wait_until="domcontentloaded", timeout=30000)

            # 轮询等 token（原来死等 6s，机器慢/挑战慢就误判失败）
            deadline = time.time() + 20
            while time.time() < deadline:
                if any(c["name"] == "xq_a_token" for c in ctx.cookies()):
                    break
                time.sleep(1)
            else:
                raise ScrapeError("浏览器通道未拿到 xq_a_token")

            pages = max(1, min(pages, MAX_ANON_PAGES))
            for pg in range(1, pages + 1):
                if pg > 1:
                    time.sleep(REQ_GAP)
                api = (f"{BASE}/statuses/user_timeline.json?"
                       f"user_id={user_id}&page={pg}&num=20&type=status&method=forUM")
                r = ctx.request.get(api, headers=_api_headers(user_id), timeout=30000)
                if r.status != 200:
                    print(f"[scraper] 浏览器通道第 {pg} 页 HTTP {r.status}，停止翻页")
                    break
                out.extend((r.json() or {}).get("statuses") or [])
        finally:
            browser.close()
    return out


# ---------------------------------------------------------------- 对外入口

def fetch_timeline(user_id, pages=2, headless=True, timeout=180):
    """抓取用户时间线（三通道）。失败抛 ScrapeError —— 绝不静默返回空列表。

    通道顺序：自建代理（CI 唯一实测可行）-> 直连（本地/风控放行时可用）-> Playwright。
    返回 [] 只代表「抓取成功、该用户没有可见帖子」，由调用方正常处理。
    """
    t0 = time.time()

    # 通道1：自建代理（首选）
    if PROXY_BASE:
        try:
            sess, tok = _proxy_get_token()
            posts, status = _timeline_proxy(sess, tok, user_id, pages)
            if status == 200:
                print(f"[scraper] ✓ 代理通道 {len(posts)} 条 / {time.time()-t0:.1f}s")
                return posts
            print(f"[scraper] ⚠️ 代理通道第1页 HTTP {status}，转直连兜底")
        except Exception as e:
            print(f"[scraper] ⚠️ 代理通道失败: {e}")
    else:
        print("[scraper] 未配置 XUEQIU_PROXY，跳过代理通道")

    # 通道2：直连（本地 / EdgeOne 放行时可用）
    try:
        sess, tok = _direct_get_token()
        posts, status = _timeline_direct(sess, user_id, pages)
        if status == 200:
            print(f"[scraper] ✓ 直连通道 {len(posts)} 条 / {time.time()-t0:.1f}s")
            return posts
        print(f"[scraper] ⚠️ 直连通道第1页 HTTP {status}，转浏览器兜底")
    except Exception as e:
        print(f"[scraper] ⚠️ 直连通道失败: {e}")

    # 通道3：Playwright 兜底
    try:
        posts = _timeline_browser(user_id, pages, headless, timeout)
        if posts:
            print(f"[scraper] ✓ 浏览器通道 {len(posts)} 条 / {time.time()-t0:.1f}s")
            return posts
        raise ScrapeError("浏览器通道返回空")
    except Exception as e:
        print(f"[scraper] ⛔ 浏览器通道失败: {e}")

    raise ScrapeError(f"三通道均失败（耗时 {time.time()-t0:.1f}s，用户 {user_id}）")


def normalize(posts):
    res = []
    for po in posts:
        res.append({
            "id": po.get("id"),
            "created_at": po.get("created_at"),
            "text": clean_text(po.get("text", "")),
            "source": po.get("source"),
            "is_retweet": bool(po.get("retweeted_status") or po.get("retweet_status_id")),
            "truncated": po.get("truncated", False),
            "user_id": po.get("user_id"),
            "user_name": ((po.get("user") or {}).get("screen_name")
                          if isinstance(po.get("user"), dict) else po.get("user_name")),
            "pics": _extract_pics(po),
        })
    seen, uniq = set(), []
    for x in res:
        if x["id"] in seen:
            continue
        seen.add(x["id"])
        uniq.append(x)
    return uniq
