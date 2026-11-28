"""Получение HLS-потоков из плеера Alloha через headless-браузер.

Alloha не отдаёт прямые ссылки в HTML/API: страница плеера генерирует
подписанные запросы к /bnsi/movies/<id> из обфусцированного JS (заголовок
borth, WebSocket и т.п.). Повторить это обычным HTTP-клиентом нельзя,
поэтому для фоллбека открываем плеер в Camoufox и перехватываем ответ
/bnsi/movies/<id> — в нём уже лежит JSON с HLS-ссылками.
"""

import html
import threading
import time

_RESOLVE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_CACHE = {}
_CACHE_TTL = 600
_WRAPPER_URL = "http://filmach.local/embed"


def resolve(iframe_url, timeout=45000):
    """Вернуть JSON /bnsi/movies/<id> для iframe-плеера Alloha."""
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(iframe_url)
        if cached and cached[0] > now:
            return cached[1]

    # Одновременно держим только один браузер: Camoufox тяжёлый.
    with _RESOLVE_LOCK:
        with _CACHE_LOCK:
            cached = _CACHE.get(iframe_url)
            if cached and cached[0] > time.time():
                return cached[1]
        data = _resolve_with_browser(iframe_url, timeout)
        with _CACHE_LOCK:
            _CACHE[iframe_url] = (time.time() + _CACHE_TTL, data)
            if len(_CACHE) > 64:
                oldest = sorted(_CACHE.items(), key=lambda item: item[1][0])[:16]
                for key, _ in oldest:
                    _CACHE.pop(key, None)
        return data


def _resolve_with_browser(iframe_url, timeout):
    from camoufox.sync_api import Camoufox

    wrapper = (
        "<!doctype html><html><body>"
        f'<iframe src="{html.escape(iframe_url, quote=True)}" '
        'width="1280" height="720" allow="autoplay"></iframe>'
        "</body></html>"
    )

    with Camoufox(headless=True, humanize=True) as browser:
        context = browser.new_context()
        page = context.new_page()
        page.route(
            _WRAPPER_URL,
            lambda route: route.fulfill(
                status=200, content_type="text/html", body=wrapper
            ),
        )
        with page.expect_response(
            lambda response: "/bnsi/movies/" in response.url
            and response.request.method == "POST",
            timeout=timeout,
        ) as response_info:
            page.goto(_WRAPPER_URL, wait_until="domcontentloaded")

        response = response_info.value
        if response.status != 200:
            raise RuntimeError(f"Alloha HTTP {response.status}")
        return response.json()
