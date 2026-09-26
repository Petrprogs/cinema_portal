# -*- coding: utf-8 -*-
"""Camoufox-транспорт для Rutracker (проходит Cloudflare Managed Challenge).

Обычные requests упираются в CF-челлендж на POST /forum/login.php и на
GET /forum/tracker.php — не помогают ни смена зеркала, ни TLS-маскировка
через curl_cffi. Camoufox (headless) проходит челлендж автоматически.

Архитектура: один фоновый поток владеет браузером (Playwright sync API
нельзя дёргать из разных потоков), остальные обращаются через очередь.
Браузер стартует лениво, при первом обращении, логин — один раз.

Использование:
    from videobalancers.RutrackerBrowser import fetch, login, browser_cookies
"""

import queue
import threading
from urllib.parse import unquote, urlparse

_CF_MARKER = "challenge-platform"


def _playwright_proxy(proxy_url):
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    proxy = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
    if parsed.password:
        proxy["password"] = unquote(parsed.password)
    return proxy


class _BrowserWorker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="rutracker-browser")
        self.tasks = queue.Queue()
        self._pw_browser = None
        self._pw_context = None
        self._pw_page = None
        self._proxy_url = None

    def run(self):
        while True:
            func, args, kwargs, box = self.tasks.get()
            try:
                box["result"] = func(*args, **kwargs)
            except Exception as e:  # noqa: BLE001 - пробрасываем вызывающему
                box["error"] = e
            finally:
                box["done"].set()

    def call(self, func, *args, **kwargs):
        box = {"done": threading.Event()}
        self.tasks.put((func, args, kwargs, box))
        box["done"].wait()
        if "error" in box:
            raise box["error"]
        return box.get("result")

    # --- методы ниже выполняются только в потоке воркера ---

    def _ensure_browser(self, proxy_url):
        if self._pw_browser is not None and self._proxy_url == proxy_url:
            return
        self._close_browser()
        from camoufox.sync_api import Camoufox

        launch_kwargs = {"headless": True, "humanize": True}
        playwright_proxy = _playwright_proxy(proxy_url)
        if playwright_proxy:
            launch_kwargs["proxy"] = playwright_proxy
            # Гео отпечатка под выходной IP прокси, иначе CF не пропускает.
            launch_kwargs["geoip"] = True
        self._pw_browser = Camoufox(**launch_kwargs).__enter__()
        self._pw_context = self._pw_browser.new_context()
        self._pw_page = self._pw_context.new_page()
        self._proxy_url = proxy_url

    def _close_browser(self):
        try:
            if self._pw_browser is not None:
                self._pw_browser.__exit__(None, None, None)
        except Exception:  # noqa: BLE001 - best effort
            pass
        self._pw_browser = None
        self._pw_context = None
        self._pw_page = None

    def _do_login(self, base_url, username, password, proxy_url):
        self._ensure_browser(proxy_url)
        page = self._pw_page
        last_error = None
        for attempt in range(3):
            try:
                page.goto(base_url + "forum/login.php", timeout=60000,
                          wait_until="domcontentloaded")
                form = page.locator(
                    'form[action="login.php"]',
                    has=page.locator('input[name="login_username"]:visible'),
                )
                form.wait_for(timeout=60000)
                login_form = form.first
                login_form.locator('input[name="login_username"]').fill(username)
                login_form.locator('input[name="login_password"]').fill(password)
                login_form.locator(
                    'input[type="submit"], button[type="submit"]').first.click()
                page.wait_for_timeout(8000)
                cookies = {c["name"]: c["value"]
                           for c in self._pw_context.cookies()}
                if "bb_session" in cookies:
                    return cookies
                last_error = "no bb_session after submit"
            except Exception as e:  # noqa: BLE001 - ретрай ниже
                last_error = e
        raise ConnectionError(f"browser login failed: {last_error}")

    def _do_fetch(self, url):
        page = self._pw_page
        if page is None:
            raise RuntimeError("browser not initialized, call login() first")
        try:
            page.goto(url, timeout=60000, wait_until="commit")
        except Exception:  # noqa: BLE001 - CF обрывает первую навигацию
            pass
        html = ""
        for _ in range(8):
            page.wait_for_timeout(5000)
            try:
                html = page.content()
            except Exception:  # noqa: BLE001 - страница ещё едет
                continue
            if _CF_MARKER not in html:
                break
        if _CF_MARKER in html:
            raise ConnectionError("cloudflare challenge not solved")
        return html

    def _do_cookies(self):
        if self._pw_context is None:
            return {}
        return {c["name"]: c["value"] for c in self._pw_context.cookies()}

    def _do_ensure_logged_in(self, base_url, username, password, proxy_url):
        cookies = self._do_cookies()
        if "bb_session" in cookies:
            return cookies
        return self._do_login(base_url, username, password, proxy_url)


_worker = _BrowserWorker()
_worker.start()
_worker_lock = threading.Lock()


def _guarded(func, *args, **kwargs):
    # Сериализуем постановку задач (очередь и так serial, lock для ясности).
    with _worker_lock:
        return _worker.call(func, *args, **kwargs)


def login(base_url, username, password, proxy_url=""):
    """Залогиниться через браузер, вернуть dict кук."""
    return _guarded(_worker._do_login, base_url, username, password,
                    proxy_url)


def ensure_logged_in(base_url, username, password, proxy_url=""):
    """Вернуть куки; залогиниться только если сессии нет."""
    return _guarded(_worker._do_ensure_logged_in, base_url, username,
                    password, proxy_url)


def fetch(url):
    """Забрать HTML страницы через браузер (ждёт прохождения CF)."""
    return _guarded(_worker._do_fetch, url)


def browser_cookies():
    """Текущие куки браузерного контекста."""
    return _guarded(_worker._do_cookies)
