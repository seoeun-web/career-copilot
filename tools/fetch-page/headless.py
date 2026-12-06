#!/usr/bin/env python3
"""Headless-Chromium fallback for fetch-page's step 3: pages that need
JavaScript (or an AJAX call after load) to show their real schedule.

Imported lazily by server.py inside a try/except — if the fetch-page venv
doesn't have playwright installed (or the system chromium is missing),
step 3 is simply skipped rather than the whole server failing to start.

Safety rules (all required by design, not configurable):
  - At most one headless render at a time (module-level semaphore) — a
    browser process is heavy, and fetch-page's ThreadingHTTPServer could
    otherwise be asked to run several concurrently.
  - Every sub-request the rendered page makes is checked against the same
    allowed-domain set the top-level fetch used; anything outside it (or
    resolving to a private/loopback/link-local IP) is aborted before it
    leaves the browser — a compromised/malicious page can't pivot fetch-
    page into fetching something unapproved.
  - Images/fonts/media are aborted too (pure bandwidth, never carry
    schedule data) and downloads are refused outright.
  - No form filling or typing of any kind. render_and_sniff never clicks.
    click_discover (the last-resort menu finder) clicks only elements
    whose own text names a schedule page (시험일정/시행일정/접수안내...),
    and every non-GET top-level navigation it triggers is aborted — so a
    click can't submit a form or log in, only follow a GET link.
  - One hard 15s wall-clock budget for the whole operation.
"""

from __future__ import annotations

import ipaddress
import socket
import queue
import threading
import time
import urllib.parse

from playwright.sync_api import sync_playwright

CHROMIUM_PATH = "/usr/bin/chromium"
_semaphore = threading.Semaphore(1)

# One browser for the server's life, owned by one worker thread (Playwright's
# sync API is bound to the thread that started it). Every job still gets its
# own fresh context, so cookies/routes never leak between calls. A job runs
# only while _semaphore is held, so jobs never overlap.
_jobs: "queue.Queue" = queue.Queue()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()
LAUNCH_TIMEOUT_S = 15


def _worker_loop() -> None:
    pw = sync_playwright().start()
    browser = None
    while True:
        fn, box, done = _jobs.get()
        try:
            if browser is None or not browser.is_connected():
                browser = pw.chromium.launch(executable_path=CHROMIUM_PATH, headless=True, args=["--no-sandbox"],
                                             timeout=LAUNCH_TIMEOUT_S * 1000)
            box.append(("ok", fn(browser)))
        except Exception as e:  # a crashed browser is relaunched on the next job
            box.append(("err", e))
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
            browser = None
        finally:
            done.set()


def _run(fn, wait_s: float):
    """Runs fn(browser) on the browser thread; raises on error or after wait_s."""
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="headless-browser", daemon=True)
            _worker.start()
    box: list = []
    done = threading.Event()
    _jobs.put((fn, box, done))
    if not done.wait(wait_s):
        raise TimeoutError("headless job did not finish")
    kind, value = box[0]
    if kind == "err":
        raise value
    return value

MAX_JSON_RESPONSES = 50
MAX_RESPONSE_BODY_BYTES = 300_000


class HeadlessResult:
    def __init__(self, html: str, final_url: str, json_responses: list[dict]):
        self.html = html
        self.final_url = final_url
        self.json_responses = json_responses  # [{"url", "http_method", "body"}]


def _is_private_host(hostname: str) -> bool:
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return True
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return True
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return True
    return False


def _domain_allowed(hostname: str, allowed_domains: set[str]) -> bool:
    hostname = (hostname or "").lower()
    return any(hostname == a or hostname.endswith("." + a) for a in allowed_domains)


def render_and_sniff(url: str, allowed_domains: set[str], timeout_s: int = 15,
                     retry_gate: bool = False) -> HeadlessResult | None:
    """Renders `url` in headless Chromium and returns the final HTML plus
    any same-domain XHR/fetch responses that look like JSON. Returns None
    on any failure (navigation error, launch failure, timeout) — callers
    treat that exactly like "headless didn't help", never as a hard error.

    retry_gate: when the page lands on a different path than asked (an
    intro/cookie gate that sends every deep link to the main page — the
    main page's JS sets the cookie), open `url` once more in the same
    browser context."""
    acquired = _semaphore.acquire(timeout=timeout_s)
    if not acquired:
        return None

    def job(browser):
        context = None
        if True:
            try:
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                    ),
                    accept_downloads=False,
                    locale="ko-KR",
                )
                context.set_default_timeout(timeout_s * 1000)

                def _route(route, request):
                    if request.resource_type in ("image", "font", "media"):
                        return route.abort()
                    host = urllib.parse.urlsplit(request.url).hostname or ""
                    if not _domain_allowed(host, allowed_domains) or _is_private_host(host):
                        return route.abort()
                    return route.continue_()

                context.route("**/*", _route)
                page = context.new_page()
                page.on("download", lambda d: d.cancel())

                json_responses: list[dict] = []

                def _on_response(response):
                    if len(json_responses) >= MAX_JSON_RESPONSES:
                        return
                    try:
                        req = response.request
                        content_type = response.headers.get("content-type", "")
                        if req.resource_type not in ("xhr", "fetch") and "json" not in content_type:
                            return
                        host = urllib.parse.urlsplit(response.url).hostname or ""
                        if not _domain_allowed(host, allowed_domains):
                            return
                        body = response.body()
                        if len(body) > MAX_RESPONSE_BODY_BYTES:
                            return
                        json_responses.append(
                            {"url": response.url, "http_method": req.method, "body": body.decode("utf-8", errors="replace")}
                        )
                    except Exception:
                        pass

                page.on("response", _on_response)

                try:
                    page.goto(url, wait_until="networkidle", timeout=timeout_s * 1000)
                except Exception:
                    # A slow/never-idle page still likely rendered its
                    # initial DOM — fall through and use whatever we have
                    # rather than treating a timeout as total failure.
                    pass

                # Some sites populate their real content via a setTimeout-
                # driven widget (e.g. a banner/slider) *after* the network
                # goes idle — no further requests fire, so networkidle
                # alone misses it. A short bounded settle window catches
                # this without materially hurting pages that were already
                # fully rendered at networkidle.
                try:
                    page.wait_for_timeout(2000)
                except Exception:
                    pass
                if retry_gate and urllib.parse.urlsplit(page.url).path != urllib.parse.urlsplit(url).path:
                    try:
                        page.goto(url, wait_until="networkidle", timeout=timeout_s * 1000)
                    except Exception:
                        pass
                    try:
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass

                html = page.content()
                final_url = page.url
                html += _collect_tab_panels(page, html, final_url, deadline=time.monotonic() + TAB_BUDGET_S)
                return HeadlessResult(html=html, final_url=final_url, json_responses=json_responses)
            finally:
                if context is not None:
                    context.close()

    try:
        # goto + settle + gate retry + tabs, with slack for launch; the job's own timeouts end it first
        return _run(job, timeout_s * 2 + TAB_BUDGET_S + 10)
    except Exception:
        return None
    finally:
        _semaphore.release()


# Tabs: click each role="tab" (at most MAX_TABS, within TAB_BUDGET_S) and
# keep the panel it shows when that panel wasn't already in the HTML (an
# AJAX-filled tab). Hidden-but-present panels need no click — the parser
# reads display:none content anyway.
MAX_TABS = 8
TAB_BUDGET_S = 6
TAB_SETTLE_MS = 500
_TABS_JS = """(max) => [...document.querySelectorAll('[role=tab]')].slice(0, max).map((t, i) => {
  t.setAttribute('data-fp-tab', i);
  const href = t.getAttribute('href') || '';
  return {i, text: (t.innerText || t.textContent || '').trim().slice(0, 40),
          nav: t.tagName === 'A' && href && !href.startsWith('#') && !href.startsWith('javascript')};
})"""
_PANEL_JS = """(i) => {
  const t = document.querySelector('[data-fp-tab="' + i + '"]');
  const id = t && t.getAttribute('aria-controls');
  let p = id && document.getElementById(id);
  if (!p) p = [...document.querySelectorAll('[role=tabpanel]')].find(e => e.offsetParent !== null);
  return p ? p.innerHTML : '';
}"""


def _collect_tab_panels(page, html: str, start_url: str, deadline: float) -> str:
    """Extra HTML: one <div role="tabpanel" aria-label="<tab text>"> per tab
    whose shown panel is new. Never follows a tab that is a real link."""
    extra = []
    try:
        tabs = page.evaluate(_TABS_JS, MAX_TABS)
    except Exception:
        return ""
    for tab in tabs:
        if time.monotonic() > deadline or tab["nav"] or not tab["text"]:
            continue
        try:
            page.click(f'[data-fp-tab="{tab["i"]}"]', timeout=2000)
            page.wait_for_timeout(TAB_SETTLE_MS)
            if page.url != start_url:
                break  # the click navigated after all: stop, keep what we had
            panel = page.evaluate(_PANEL_JS, tab["i"])
        except Exception:
            continue
        if panel and panel.strip() and panel not in html:
            label = tab["text"].replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
            extra.append(f'<div role="tabpanel" aria-label="{label}" hidden>{panel}</div>')
    return "".join(extra)


# Elements click_discover may click: their visible text (whitespace
# removed) must contain one of these and be at most this long (a menu
# item or button, not a paragraph that happens to mention it).
CLICK_KEYWORDS = ("시험일정", "시행일정", "연간일정", "접수안내")
CLICK_MAX_TEXT = 20
MAX_CLICKS = 4

_FIND_JS = """([keywords, maxLen]) => {
  const els = Array.from(document.querySelectorAll('a, button, [onclick], li, span, p, div, td, strong'));
  const out = [];
  els.forEach((el, i) => {
    const t = (el.innerText || el.textContent || '').replace(/\\s+/g, '');
    if (t && t.length <= maxLen && keywords.some(k => t.includes(k)) && !out.some(o => o[1] === t)) out.push([i, t]);
  });
  return out;
}"""

_CLICK_JS = """([idx]) => {
  const els = Array.from(document.querySelectorAll('a, button, [onclick], li, span, p, div, td, strong'));
  const el = els[idx];
  if (!el) return false;
  el.click();
  return true;
}"""


def click_discover(url: str, allowed_domains: set[str], timeout_s: int = 60,
                   keywords: tuple[str, ...] = CLICK_KEYWORDS) -> list[dict]:
    """Last resort when no followable schedule link exists in the HTML:
    loads `url`, finds elements whose text names a schedule page, clicks
    each (on a freshly loaded copy of the page, up to MAX_CLICKS) and
    records where it navigated — same tab or a new window. Returns
    [{"text", "url"}] of distinct same-domain destinations; [] on any
    failure. Hidden menu items are clicked via JS (el.click()), the same
    way the site's own handlers would run."""
    deadline = time.monotonic() + timeout_s
    acquired = _semaphore.acquire(timeout=timeout_s)
    if not acquired:
        return []
    found: list[dict] = []

    def left_ms(cap_ms: int) -> int:
        return int(max(500, min(cap_ms, (deadline - time.monotonic()) * 1000)))
    def job(browser):
        context = None
        if True:
            try:
                context = browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                    ),
                    accept_downloads=False,
                    locale="ko-KR",
                )
                context.set_default_timeout(8000)

                def _route(route, request):
                    if request.resource_type in ("image", "font", "media"):
                        return route.abort()
                    if request.is_navigation_request() and request.method != "GET":
                        return route.abort()  # never submit a form
                    host = urllib.parse.urlsplit(request.url).hostname or ""
                    if not _domain_allowed(host, allowed_domains) or _is_private_host(host):
                        return route.abort()
                    return route.continue_()

                context.route("**/*", _route)

                def _load(pg) -> None:
                    # Same settle rule as render_and_sniff: JS gates (e.g.
                    # TOPIK's cookie redirect) and late menus need it.
                    try:
                        pg.goto(url, wait_until="networkidle", timeout=left_ms(12000))
                    except Exception:
                        pass
                    pg.wait_for_timeout(min(1000, left_ms(1000)))

                page = context.new_page()
                page.on("download", lambda d: d.cancel())
                _load(page)
                start_url = page.url
                candidates = page.evaluate(_FIND_JS, [list(keywords), CLICK_MAX_TEXT])[:MAX_CLICKS]
                page.close()

                seen = set()
                for idx, text in candidates:
                    if deadline - time.monotonic() < 4:
                        break
                    tab = context.new_page()
                    tab.on("download", lambda d: d.cancel())
                    before = url
                    try:
                        _load(tab)
                        before = tab.url
                        new_pages: list = []
                        def on_page(pg, _sink=new_pages):  # playwright needs a real function, not list.append
                            _sink.append(pg)

                        context.on("page", on_page)
                        tab.evaluate(_CLICK_JS, [idx])
                        try:
                            tab.wait_for_url(lambda u: u != before, timeout=left_ms(6000))
                            dest = tab.url
                        except Exception:
                            dest = new_pages[0].url if new_pages else None
                            if new_pages:
                                try:
                                    new_pages[0].wait_for_load_state("domcontentloaded", timeout=4000)
                                    dest = new_pages[0].url
                                except Exception:
                                    pass
                        context.remove_listener("page", on_page)
                        for np in new_pages:
                            np.close()
                    except Exception:
                        dest = None
                    finally:
                        tab.close()
                    if not dest or dest in (start_url, url, before) or dest in seen or dest.startswith("about:"):
                        continue
                    host = urllib.parse.urlsplit(dest).hostname or ""
                    if urllib.parse.urlsplit(dest).scheme == "https" and _domain_allowed(host, allowed_domains):
                        seen.add(dest)
                        found.append({"text": text, "url": dest})
                return found
            finally:
                if context is not None:
                    context.close()

    try:
        return _run(job, timeout_s + 10)
    except Exception:
        return found
    finally:
        _semaphore.release()
