"""Провайдер filmach.tv.

Кинопортал отдаёт карточку по Kinopoisk ID: /film/<kp_id> или /serial/<kp_id>.
Для получения потоков используем встроенный плеер Collaps: его embed-страница
содержит готовый HLS/DASH-манифест (для сериалов — плейлист со всеми сезонами
и сериями). Ссылки на CDN подписанные и живут ограниченное время, поэтому
получаем их на каждый запрос.
"""

import json
import re
import time
from urllib.parse import urlencode

import curl_cffi


class FilmachTvApi:
    BASE_URL = "https://filmach.tv"

    def __init__(self, timeout=30):
        self.timeout = timeout
        self.headers = {
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        }

    def _get(self, url, referer=None, as_json=False):
        headers = dict(self.headers)
        if referer:
            headers["Referer"] = referer
        last_error = None
        for attempt in range(3):
            try:
                with curl_cffi.Session(impersonate="chrome131") as session:
                    response = session.get(
                        url,
                        headers=headers,
                        timeout=self.timeout,
                        allow_redirects=True,
                    )
                if response.status_code >= 500 and attempt < 2:
                    last_error = RuntimeError(f"HTTP {response.status_code}")
                    time.sleep(0.4 * (attempt + 1))
                    continue
                response.raise_for_status()
                return response.json() if as_json else response.text
            except Exception as e:
                last_error = e
                if attempt >= 2:
                    raise
                time.sleep(0.4 * (attempt + 1))
        raise last_error or RuntimeError("request failed")

    def get_item(self, kp_id):
        """Карточка фильма/сериала по Kinopoisk ID."""
        data = self._get(
            f"{self.BASE_URL}/api/items/{kp_id}", as_json=True
        )
        return data.get("item") if isinstance(data, dict) else None

    def get_players(self, kp_id):
        data = self._get(
            f"{self.BASE_URL}/api/items/{kp_id}/players", as_json=True
        )
        return data.get("players", []) if isinstance(data, dict) else []

    def get_player_url(self, kp_id, player_id):
        for player in self.get_players(kp_id):
            if player.get("id") == player_id and player.get("url"):
                return player["url"]
        return None

    def get_collaps_url(self, kp_id):
        return self.get_player_url(kp_id, "collaps")

    def get_alloha_url(self, kp_id):
        return self.get_player_url(kp_id, "alloha")

    def get_playback(self, kp_id, season=None, episode=None):
        """Данные для воспроизведения: карточка, сезоны, поток и субтитры.

        Для сериала season/episode можно не указывать — вернётся плейлист
        с доступными сезонами (current — серия по умолчанию).
        """
        item = self.get_item(kp_id)
        if not item:
            return None

        collaps_url = self.get_collaps_url(kp_id)
        if not collaps_url:
            return {"item": item, "error": "Плеер Collaps недоступен"}

        params = {}
        if season:
            params["season"] = season
        if episode:
            params["episode"] = episode
        if params:
            sep = "&" if "?" in collaps_url else "?"
            collaps_url = f"{collaps_url}{sep}{urlencode(params)}"

        page_type = "serial" if item.get("type") == "serial" else "film"
        referer = f"{self.BASE_URL}/{page_type}/{kp_id}"
        html = self._get(collaps_url, referer=referer)

        payload = _parse_collaps_payload(html)
        return {
            "item": item,
            "collaps_url": collaps_url,
            "playlist": payload.get("playlist"),
            "source": payload.get("source"),
            "current": payload.get("current"),
        }

    def fetch_master(self, master_url):
        """Скачать HLS master-плейлист (CDN требует браузерный TLS)."""
        return self._get(master_url, referer=f"{self.BASE_URL}/")

    def get_alloha_data(self, kp_id, season=None, episode=None):
        """Карточка, iframe Alloha и fileList со всеми сезонами/сериями."""
        item = self.get_item(kp_id)
        if not item:
            return None

        alloha_url = self.get_alloha_url(kp_id)
        if not alloha_url:
            return {"item": item, "error": "Плеер Alloha недоступен"}

        params = []
        if season:
            params.append(("season", season))
        if episode:
            params.append(("episode", episode))
        if params:
            sep = "&" if "?" in alloha_url else "?"
            alloha_url = f"{alloha_url}{sep}{urlencode(params)}"

        page_type = "serial" if item.get("type") == "serial" else "film"
        page = self._get(
            alloha_url, referer=f"{self.BASE_URL}/{page_type}/{kp_id}"
        )
        file_list = parse_alloha_filelist(page)
        if not file_list:
            return {
                "item": item,
                "url": alloha_url,
                "error": "Не удалось разобрать список серий Alloha",
            }
        return {"item": item, "url": alloha_url, "file_list": file_list}

    def get_master_variants(self, master_url):
        """Список доступных качеств HLS: [{'height': 720, 'width': 1280, ...}]."""
        return parse_master_variants(self.fetch_master(master_url))


def _parse_collaps_payload(html):
    """Достать source/playlist из вызова makePlayer({...}) на embed-странице."""
    invocation = html.rfind("makePlayer({")
    if invocation == -1:
        return {}
    body = html[invocation:]

    playlist = None
    source = None
    current = None

    seasons = _json_value_after(body, "seasons")
    if isinstance(seasons, list):
        playlist = {"seasons": seasons}
        current = _json_value_after(body, "current")

    source = _json_value_after(body, "source")
    if not isinstance(source, dict):
        source = None

    # На случай невалидного JSON (одиночные кавычки/JS-конструкции) —
    # вытаскиваем хотя бы ссылки регулярками.
    if source is None:
        hls = _first_string(body, "hls")
        dash = _first_string(body, "dash")
        if hls or dash:
            source = {"hls": hls, "dash": dash}
            audio = _json_value_after(body, "audio")
            if isinstance(audio, dict):
                source["audio"] = audio
            cc = _json_value_after(body, "cc")
            if isinstance(cc, list):
                source["cc"] = cc

    return {"playlist": playlist, "source": source, "current": current}


def _json_value_after(text, key):
    """Найти `key:` и распарсить следующее JSON-значение (объект/массив)."""
    pattern = re.compile(r"""["']?%s["']?\s*:\s*""" % re.escape(key))
    for match in pattern.finditer(text):
        start = text.find("{", match.end())
        start_arr = text.find("[", match.end())
        if start_arr != -1 and (start == -1 or start_arr < start):
            start = start_arr
        if start == -1:
            continue
        try:
            value, _ = json.JSONDecoder().raw_decode(text[start:])
            return value
        except ValueError:
            continue
    return None


def _first_string(text, key):
    pattern = re.compile(r"""["']?%s["']?\s*:\s*["']([^"']+)["']""" % re.escape(key))
    match = pattern.search(text)
    return match.group(1).replace("\\/", "/") if match else None


def _js_unescape(value):
    """Аккуратно раскодировать JS-строку, не ломая кириллицу."""
    value = re.sub(
        r"\\u([0-9a-fA-F]{4})",
        lambda match: chr(int(match.group(1), 16)),
        value,
    )
    return (
        value.replace("\\/", "/")
        .replace("\\'", "'")
        .replace('\\"', '"')
    )


def parse_alloha_filelist(page_html):
    """Достать fileList из HTML-страницы плеера Alloha."""
    match = re.search(
        r"(?:const|var|let)\s+fileList\s*=\s*JSON\.parse\('(.+?)'\);",
        page_html,
        re.S,
    )
    if not match:
        return None
    try:
        return json.loads(_js_unescape(match.group(1)))
    except ValueError:
        return None


def alloha_seasons(file_list):
    """Сезоны Alloha: {номер сезона: [номера серий]}."""
    result = {}
    for season, episodes in (file_list.get("all") or {}).items():
        if not str(season).isdigit() or not isinstance(episodes, dict):
            continue
        episode_numbers = sorted(
            int(episode)
            for episode in episodes
            if str(episode).isdigit()
        )
        result[int(season)] = episode_numbers
    return result


def _parse_hls_attributes(value):
    """Разобрать строку атрибутов HLS (запятые внутри кавычек не считаются)."""
    parts = []
    current = []
    in_quotes = False
    for char in value:
        if char == '"':
            in_quotes = not in_quotes
            current.append(char)
        elif char == "," and not in_quotes:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current))

    attributes = {}
    for part in parts:
        if "=" not in part:
            continue
        key, raw_value = part.split("=", 1)
        attributes[key.strip().upper()] = raw_value.strip().strip('"')
    return attributes


def _variant_info(tag_line):
    attributes = _parse_hls_attributes(tag_line.split(":", 1)[1])
    width = height = 0
    resolution = attributes.get("RESOLUTION") or ""
    if "x" in resolution:
        try:
            width, height = (int(part) for part in resolution.lower().split("x", 1))
        except ValueError:
            width = height = 0
    try:
        bandwidth = int(attributes.get("BANDWIDTH") or 0)
    except ValueError:
        bandwidth = 0
    return {
        "width": width,
        "height": height,
        "bandwidth": bandwidth,
        "resolution": resolution,
        "codecs": attributes.get("CODECS") or "",
        "audio_group": attributes.get("AUDIO") or "",
    }


def parse_master_variants(master_text):
    """Уникальные качества из HLS master-плейлиста."""
    variants = {}
    for line in master_text.splitlines():
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        info = _variant_info(line)
        if not info["height"]:
            continue
        key = info["height"]
        current = variants.get(key)
        if not current or info["bandwidth"] > current["bandwidth"]:
            variants[key] = info
    return sorted(variants.values(), key=lambda item: item["height"], reverse=True)


def _mirror_score(info, uri_line):
    """Чем выше, тем предпочтительнее зеркало варианта. Failover-зеркала
    (AUDIO="failover-..." / хост x-bc) у CDN часто мертвы с нашего хоста —
    плеер без дедупа выбирает именно их, и поток падает по таймауту."""
    score = 0
    if str(info.get("audio_group") or "").lower().startswith("failover"):
        score -= 10
    host = uri_line.strip().split("?", 1)[0]
    host = host.split("/")[2] if "://" in host else host
    if "x-bc" in host:
        score -= 5
    return score


def filter_master_playlist(master_text, height=None, audio="default"):
    """Оставить варианты выбранной высоты (height=None — все), схлопнуть
    зеркальные дубли одного варианта в один (предпочтительно не-failover)
    и урезать аудио-рендишены: audio='default' — только DEFAULT-рендишен
    каждой группы, audio='<NAME>' — только этот, audio='all' — все.

    Зачем резать рендишены: ffmpeg/mpv при открытии и каждом seek пробируют
    КАЖДУЮ аудиодорожку группы (тянут первые сегменты всех дубляжей), из-за
    чего перемотка на Filmach.tv занимала 5-40 секунд."""
    try:
        target_height = int(height) if height not in (None, "") else None
    except (TypeError, ValueError):
        target_height = None

    lines = master_text.splitlines()
    result = []
    chosen = {}  # (resolution, bandwidth, codecs) -> (pos in result, score)
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("#EXT-X-STREAM-INF:"):
            if index + 1 >= len(lines):
                break
            info = _variant_info(line)
            if target_height is None or info["height"] == target_height:
                uri_line = lines[index + 1]
                key = (info["resolution"], info["bandwidth"], info["codecs"])
                score = _mirror_score(info, uri_line)
                if key in chosen:
                    pos, prev_score = chosen[key]
                    if score > prev_score:
                        result[pos] = line
                        result[pos + 1] = uri_line
                        chosen[key] = (pos, score)
                else:
                    chosen[key] = (len(result), score)
                    result.append(line)
                    result.append(uri_line)
            index += 2
            continue
        result.append(line)
        index += 1

    # Выбросить EXT-X-MEDIA аудио-группы, на которые больше никто не ссылается
    # (осиротевшие failover-группы).
    referenced = set()
    for kept in result:
        if kept.startswith("#EXT-X-STREAM-INF:"):
            group = _variant_info(kept).get("audio_group")
            if group:
                referenced.add(group)
    if referenced:
        pruned = []
        for kept in result:
            if kept.startswith("#EXT-X-MEDIA:"):
                attrs = _parse_hls_attributes(kept.split(":", 1)[1])
                if (attrs.get("TYPE") or "").upper() == "AUDIO" and \
                        attrs.get("GROUP-ID") and attrs["GROUP-ID"] not in referenced:
                    continue
            pruned.append(kept)
        result = pruned

    # Урезать аудио-рендишены внутри оставшихся групп (см. docstring).
    mode = str(audio or "default").lower()
    if mode != "all":
        groups = {}
        for pos, kept in enumerate(result):
            if kept.startswith("#EXT-X-MEDIA:"):
                attrs = _parse_hls_attributes(kept.split(":", 1)[1])
                if (attrs.get("TYPE") or "").upper() == "AUDIO" and attrs.get("GROUP-ID"):
                    groups.setdefault(attrs["GROUP-ID"], []).append((pos, attrs))
        drop = set()
        for renditions in groups.values():
            pick = None
            if mode != "default":
                pick = next((pos for pos, at in renditions
                             if (at.get("NAME") or "").lower() == mode), None)
            if pick is None:
                pick = next((pos for pos, at in renditions
                             if (at.get("DEFAULT") or "").upper() == "YES"),
                            renditions[0][0])
            drop.update(pos for pos, _at in renditions if pos != pick)
        if drop:
            result = [line for pos, line in enumerate(result) if pos not in drop]
    return "\n".join(result) + "\n"
