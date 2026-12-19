import atexit
import base64
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from functools import lru_cache
from urllib.parse import quote_plus, unquote_plus, urljoin, urlparse

import curl_cffi
import requests
import yt_dlp
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    request,
    send_file,
    send_from_directory,
    stream_with_context,
    url_for,
)
from flask_caching import Cache
from flask_cors import CORS

import VideoBalancersApi
from utils import *
from videobalancers import (
    AllohaBrowser,
    FilmachRutube,
    FilmachTvApi,
    HdRezkaApi,
    RutrackerApi,
    VkVideoApi,
)

try:
    import config
except ImportError:
    print("config.py not found! Exiting...")
    exit()

# Initialize Flask app
app = Flask(__name__)
app.config.from_mapping(config.cache_config)
CORS(app)
cache = Cache(app)
cache.init_app(app)

# Global state
app_state = {
    "data": {},
    "rezka": None,
    "balancers_api": None,
    "kp_id_to_title": {},
    "kp_id_to_title_rus": {},
    # id -> htorrent streamURL. Только в памяти: ссылки htorrent нельзя
    # передавать в query (двойное кодирование/декодирование их ломает).
    "htorrent_streams": {},
}


def save_app_state():
    """Save app_state to disk"""
    if os.path.isdir("app_state.json"):
        print("WARNING: app_state.json is a directory (stale docker mount?), "
              "state will not persist. Remove it on host and recreate as file.")
        return
    try:
        state_to_save = {
            "data": app_state.get("data", {}),
            "rezka_url": app_state.get("rezka").url if app_state.get("rezka") else None,
            "balancers_api_data": (
                getattr(app_state.get("balancers_api"), "__dict__", {})
                if app_state.get("balancers_api")
                else {}
            ),
            "kp_id_to_title": app_state.get("kp_id_to_title", {}),
            "kp_id_to_title_rus": app_state.get("kp_id_to_title_rus", {}),
        }

        with open("app_state.json", "w", encoding="utf-8") as f:
            json.dump(state_to_save, f, indent=2, ensure_ascii=False)
        print("App state saved successfully")
    except Exception as e:
        print(f"Error saving app state: {e}")


def load_app_state():
    """Load app_state from disk"""
    if os.path.isdir("app_state.json"):
        print("WARNING: app_state.json is a directory (stale docker mount?), "
              "starting with empty state. Remove it on host and recreate as file.")
        return False
    try:
        if os.path.exists("app_state.json"):
            if os.path.getsize("app_state.json") == 0:
                return False  # свежий touch, состояние пустое — это нормально
            with open("app_state.json", "r", encoding="utf-8") as f:
                saved_state = json.load(f)

            # Restore basic data
            app_state["data"] = saved_state.get("data", {})
            app_state["kp_id_to_title"] = saved_state.get("kp_id_to_title", {})
            app_state["kp_id_to_title_rus"] = saved_state.get("kp_id_to_title_rus", {})

            # Recreate rezka instance if URL exists
            if saved_state.get("rezka_url"):
                app_state["rezka"] = HdRezkaApi.HdRezkaApi(
                    saved_state["rezka_url"],
                    email=config.REZKA_EMAIL,
                    password=config.REZKA_PASSWORD,
                )

            print("App state loaded successfully")
            return True
    except Exception as e:
        print(f"Error loading app state: {e}")
    return False


# Helper functions
def get_icon(item_type):
    """Return the appropriate icon based on the item type."""

    return (
        url_for("resources", res="film.png", _external=True)
        if item_type == "films"
        else url_for("resources", res="film.png", _external=True)
    )


def maybe_proxy_stream_url(url):
    """Return a local HTTP proxy URL for HTTPS streams when enabled."""
    if not url or not config.ENABLE_HTTP_PROXY_STREAMS:
        return url
    if url.startswith("http://") or url.startswith("https://"):
        return f"{request.host_url}stream_proxy?url={quote_plus(url)}"
    return url


def image_url_for_client(url):
    """WebP-обложки не читаются на части приставок — отдаём их как JPEG."""
    if not url:
        return url
    clean_url = url.split("?", 1)[0].lower()
    if clean_url.endswith(".webp"):
        return f"{request.host_url}image_proxy?url={quote_plus(url)}"
    return url


def create_channel_item(
    title,
    icon,
    description=None,
    playlist_url=None,
    menu=None,
    parser=None,
    stream_url=None,
    subtitles=None,
):
    """Create a standardized channel item dictionary."""
    item = {"title": title, "logo_30x30": icon, "description": description}
    if menu:
        item["menu"] = menu
    if parser:
        item["parser"] = parser
    if playlist_url:
        item["playlist_url"] = playlist_url
    if stream_url:
        item["stream_url"] = stream_url
    if subtitles:
        item["subtitles"] = subtitles
    return item


# Routes
@app.route("/")
@auth_required
def main_page():
    index_page = load_json("templates/main_page.json")
    for channel in index_page["channels"]:
        channel["playlist_url"] = channel["playlist_url"].replace(
            "http://94.177.51.191/", request.host_url
        )
        channel["logo_30x30"] = channel["logo_30x30"].replace(
            "http://94.177.51.191/", request.host_url
        )
    return jsonify(index_page)


@app.route("/bookmarks/", strict_slashes=False)
@auth_required
def watched():
    db_dict = load_json("db.json")
    response_template = load_json("templates/search_result_page.json")
    db_dict["bookmarks"].reverse()

    for item in db_dict["bookmarks"]:
        if item.get("is_local"):
            # Для локальных видео используем прямой URL
            item_url = item["url"]
        else:
            base64_url = base64.b64encode(item["url"].encode()).decode()
            item_url = item["url"]

        response_template["channels"].append(
            create_channel_item(
                title=item["title"],
                icon=url_for("resources", res="film.png", _external=True),
                description=item["description"],
                playlist_url=item_url,
                menu=(
                    [
                        {
                            "title": "Из избранного",
                            "playlist_url": f"{request.host_url}rem_from_fav?url={base64.b64encode(item_url.encode()).decode()}",
                        }
                    ]
                    if not item.get("is_local")
                    else [
                        {
                            "title": "Из избранного",
                            "playlist_url": f"{request.host_url}rem_from_fav?url={base64.b64encode(item_url.encode()).decode()}",
                        }
                    ]
                ),
            )
        )
    return jsonify(response_template)


@app.route("/add_to_fav/", strict_slashes=False)
def add_to_fav():
    feed_response = load_json("templates/search_result_page.json")
    db_dict = load_json("db.json")

    url = request.args.get("url")
    item_info = next(
        item
        for item in app_state["data"].get("search", {}).get("channels", [])
        if item["playlist_url"] == url
    )

    if not any(item for item in db_dict["bookmarks"] if item.get("url") == url):
        db_dict["bookmarks"].append(
            {
                "url": url,
                "description": item_info["description"],
                "title": item_info["title"],
            }
        )

    save_json("db.json", db_dict)
    feed_response.update({"notify": "Успешно добавлено в избранное", "cmd": "stop();"})
    return jsonify(feed_response)


@app.route("/rem_from_fav/", strict_slashes=False)
def rem_from_fav():
    feed_response = load_json("templates/search_result_page.json")
    db_dict = load_json("db.json")

    url = base64.b64decode(request.args.get("url")).decode()
    db_dict["bookmarks"] = [d for d in db_dict["bookmarks"] if d["url"] != url]

    save_json("db.json", db_dict)
    feed_response.update(
        {"notify": "Успешно удалено из избранного", "cmd": "stop();reload();"}
    )
    return jsonify(feed_response)


@app.route("/rezka/process_item/", strict_slashes=False)
@cache.cached(query_string=True)
def rezka_process_item():
    response_template = load_json("templates/search_result_page.json")
    url = request.args.get("url")
    if request.args.get("e"):
        return handle_episode(response_template, url)
    if request.args.get("s"):
        return handle_season(response_template, url)
    if request.args.get("translation"):
        return handle_translation(response_template, url)

    return handle_url(response_template, url)


def handle_episode(response_template, url):
    """Handle the episode request."""
    if not app_state.get("rezka"):
        app_state["rezka"] = HdRezkaApi.HdRezkaApi(
            url, email=config.REZKA_EMAIL, password=config.REZKA_PASSWORD
        )

    streams = app_state["rezka"].getStream(
        request.args.get("s"),
        request.args.get("e"),
        translation=request.args.get("translation"),
    )

    for i, (res, stream_url) in enumerate(streams.videos.items(), start=1):
        clean_url = stream_url.split(":hls")[0].replace("https", "http")

        response_template["channels"].append(
            create_channel_item(
                title=f"{app_state['rezka'].name} {res}",
                icon=url_for("resources", res="film.png", _external=True),
                parser=f"{request.host_url}mark_watched?url={url}&e={request.args.get('e')}&s={request.args.get('s')}",
                stream_url=clean_url,
            )
        )

    return jsonify(response_template)


def handle_season(response_template, url):
    """Handle the season request."""
    if not app_state.get("rezka"):
        app_state["rezka"] = HdRezkaApi.HdRezkaApi(
            url, email=config.REZKA_EMAIL, password=config.REZKA_PASSWORD
        )
        if not app_state.get("transl"):
            seasons = app_state["rezka"].getSeasons()
            app_state["transl"] = next(
                translation
                for translation in seasons.values()
                if translation["translator_id"] == str(request.args.get("translation"))
            )

    episodes = app_state["transl"]["episodes"][request.args.get("s")]

    for episode_number in range(1, len(episodes) + 1):
        response_template["channels"].append(
            create_channel_item(
                title=f"Эпизод {episode_number}",
                icon=url_for("resources", res="film.png", _external=True),
                playlist_url=f"{request.host_url}rezka/process_item?url={url}&translation={request.args.get('translation')}"
                f"&s={request.args.get('s')}&e={episode_number}",
            )
        )

    return jsonify(response_template)


def handle_translation(response_template, url):
    """Handle the translation request."""
    if not app_state.get("rezka"):
        app_state["rezka"] = HdRezkaApi.HdRezkaApi(
            url, email=config.REZKA_EMAIL, password=config.REZKA_PASSWORD
        )

    if app_state["rezka"].type == "video.movie":
        streams = app_state["rezka"].getStream(
            "1", "1", translation=request.args.get("translation")
        )
        subs = [
            [sub[1]["title"], sub[1]["link"]]
            for sub in streams.subtitles.subtitles.items()
        ]

        for i, (res, stream_url) in enumerate(streams.videos.items(), start=1):
            clean_url = stream_url.split(":hls")[0].replace("https", "http")

            response_template["channels"].append(
                create_channel_item(
                    title=f"{app_state['rezka'].name} {res}",
                    icon=url_for("resources", res="film.png", _external=True),
                    stream_url=clean_url,
                    subtitles=subs,
                )
            )

        return jsonify(response_template)

    seasons = app_state["rezka"].getSeasons()
    app_state["transl"] = next(
        translation
        for translation in seasons.values()
        if translation["translator_id"] == str(request.args.get("translation"))
    )

    for season in app_state["transl"]["seasons"].keys():
        response_template["channels"].append(
            create_channel_item(
                title=f"Сезон {season}",
                icon=url_for("resources", res="series.png", _external=True),
                playlist_url=f"{request.host_url}rezka/process_item?url={url}&translation={request.args.get('translation')}&s={season}",
            )
        )

    return jsonify(response_template)


def handle_url(response_template, url):
    """Handle the URL request, getting translations."""
    app_state["rezka"] = HdRezkaApi.HdRezkaApi(
        url, email=config.REZKA_EMAIL, password=config.REZKA_PASSWORD
    )
    translations = app_state["rezka"].getTranslations()

    for tr_name, tr_id in translations.items():
        response_template["channels"].append(
            create_channel_item(
                title=tr_name if tr_name else "По умолчанию",
                icon=url_for("resources", res="series.png", _external=True),
                playlist_url=f"{request.host_url}rezka/process_item?url={url}&translation={tr_id}",
            )
        )

    return jsonify(response_template)


@app.route("/mark_watched/", strict_slashes=False)
def mark_watched():
    db_dict = load_json("db.json")
    url = request.args.get("url")

    if request.args.get("s") and not any(
        item
        for item in db_dict["watched"]
        if (
            item["url"] == url
            and item.get("season") == request.args.get("season")
            and item.get("episode") == request.args.get("episode")
        )
    ):
        db_dict["watched"].append(
            {
                "url": url,
                "episode": request.args.get("episode"),
                "season": request.args.get("season"),
            }
        )
    elif not request.args.get("episode") and not any(
        item for item in db_dict["watched"] if item["url"] == url
    ):
        db_dict["watched"].append({"url": url})

    save_json("db.json", db_dict)
    return jsonify({"message": "Success"})


@app.route("/res/<res>", strict_slashes=False)
def resources(res):
    return send_file("res/" + res, as_attachment=True)


# Kinopoisk search route
@app.route("/search", strict_slashes=False)
def turbo_search():
    search_data = load_json("templates/search_result_page.json")
    query = (request.args.get("search") or "").strip()
    if not query:
        message = "Введите поисковый запрос"
        search_data["notify"] = message
        search_data["channels"].append(
            create_channel_item(
                title=message,
                icon=url_for("resources", res="film.png", _external=True),
            )
        )
        return jsonify(search_data)

    balancers_api = VideoBalancersApi.VideoBalancersApi()
    search_result = balancers_api.search(query)
    films = search_result.get("films") if isinstance(search_result, dict) else None
    if not isinstance(films, list) or not films:
        error = search_result.get("error") if isinstance(search_result, dict) else None
        if error:
            print(f"Kinopoisk search error: {error}")
            message = "Поиск временно недоступен. Попробуйте позже."
        else:
            message = "Ничего не найдено"
        search_data["notify"] = message
        search_data["channels"].append(
            create_channel_item(
                title=message,
                icon=url_for("resources", res="film.png", _external=True),
                description=f"Запрос: {query}",
            )
        )
        return jsonify(search_data)

    # Ensure mappings exist
    if "kp_id_to_title" not in app_state:
        app_state["kp_id_to_title"] = {}
    if "kp_id_to_title_rus" not in app_state:
        app_state["kp_id_to_title_rus"] = {}

    for item in films:
        film_id = item.get("filmId")
        if not film_id:
            continue
        year = str(item.get("year") or "")
        name_en = item.get("nameEn") or ""
        name_ru = item.get("nameRu") or ""
        item_title = name_ru or name_en or f"Кинопоиск {film_id}"

        # Store both English and Russian mappings for later use
        app_state["kp_id_to_title"][str(film_id)] = (
            f"{name_en} {year}".strip() if name_en else name_ru
        )
        app_state["kp_id_to_title_rus"][str(film_id)] = (
            f"{name_ru} {year}".strip() if name_ru else name_en
        )

        description_text = item.get("description") or ""
        if description_text:
            first_period = description_text.find(".")
            second_period = description_text.find(".", first_period + 1)
            description_slice = (
                description_text[:second_period]
                if second_period != -1
                else description_text
            )
        else:
            description_slice = ""

        countries = ", ".join(
            country.get("country", "")
            for country in item.get("countries") or []
            if isinstance(country, dict)
        )
        genres = ", ".join(
            genre.get("genre", "")
            for genre in item.get("genres") or []
            if isinstance(genre, dict)
        )
        description = (
            f'<img style="float: left; padding-right: 15px" src="{image_url_for_client(item.get("posterUrlPreview") or "")}">'
            f"{year}<br>"
            f"{countries}<br>"
            f"Жанры: {genres}<br>"
            f"Оценка Кинопоиск: {item.get('rating') or ''}<br>"
            f"{description_slice}"
        )
        search_data["channels"].append(
            create_channel_item(
                title=item_title,
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                playlist_url=f"{request.host_url}process_item?id={film_id}",
                menu=[
                    {
                        "title": "В избранное",
                        "playlist_url": f"{request.host_url}add_to_fav?url={request.host_url}process_item?id={film_id}",
                    }
                ],
            )
        )

    return jsonify(search_data)


@app.route("/process_item", strict_slashes=False)
def process_item():
    response_template = load_json("templates/search_result_page.json")
    if not request.args.get("source"):
        kp_id = request.args.get("id")
        # Use title from mapping if needed
        title = app_state.get("kp_id_to_title", {}).get(str(kp_id))
        query_params = {"query": title, "kp_id": kp_id}

        providers = VideoBalancersApi.VideoBalancersApi(kp_id).get_providers(
            query_params
        )

        for provider in providers:
            provider_title = (
                "Filmach.tv" if provider == "filmachtv" else provider.capitalize()
            )
            response_template["channels"].append(
                create_channel_item(
                    title=provider_title,
                    icon=url_for("resources", res="film.png", _external=True),
                    playlist_url=f"{clean_url_from_unwanted_params(request.url)}&source={provider}",
                )
            )
        return response_template
    else:
        source = request.args.get("source")
        return handle_cdn(response_template, source)


def handle_cdn(response_template, cdn_name):
    """Handle CDN source selection."""
    kp_id = request.args.get("id")
    title = app_state.get("kp_id_to_title", {}).get(str(kp_id))
    query_params = {"query": title, "kp_id": kp_id}
    app_state["balancers_api"] = VideoBalancersApi.VideoBalancersApi(
        kp_id
    ).get_provider(cdn_name, query_params)
    if cdn_name == "hdRezka":
        return redirect(
            f"{request.host_url}rezka/process_item?url={app_state['balancers_api'].url}",
            302,
        )
    elif cdn_name == "rutracker":
        return redirect(f"{request.host_url}/tracker/process_item?kp_id={kp_id}", 302)
    elif cdn_name == "filmach":
        return redirect(f"{request.host_url}/filmach/process_item?kp_id={kp_id}", 302)
    elif cdn_name == "filmachtv":
        return redirect(f"{request.host_url}/filmachtv/process_item?kp_id={kp_id}", 302)
    elif cdn_name == "vkvideo":
        return redirect(f"{request.host_url}/vkvideo/process_item?kp_id={kp_id}", 302)


@app.route("/local_videos/", strict_slashes=False)
@auth_required
def local_videos():
    """Display list of local video files"""
    response_template = load_json("templates/search_result_page.json")
    video_files = scan_local_videos(config.LOCAL_VIDEO_DIRS)

    if not video_files:
        response_template["channels"].append(
            create_channel_item(
                title="Локальных видео не найдено",
                icon=url_for("resources", res="film.png", _external=True),
                description=f"Проверенные директории: {', '.join(config.LOCAL_VIDEO_DIRS)}",
            )
        )
        return jsonify(response_template)

    for video in video_files:
        # Кодируем путь для безопасной передачи в URL
        encoded_path = base64.b64encode(video["path"].encode()).decode()

        menu = [
            {
                "title": "Добавить в избранное",
                "playlist_url": f"{request.host_url}add_local_to_fav?path={encoded_path}&title={base64.b64encode(video['title'].encode()).decode()}",
            }
        ]
        dubbed_job_id = None
        if _dub_enabled():
            srt_path = _find_sibling_srt(video["path"])
            if srt_path:
                backend, voice = _dub_backend_voice()
                menu.append(
                    {
                        "title": f"Озвучить субтитры ({backend})",
                        "playlist_url": f"{request.host_url}dub_local?path={encoded_path}",
                    }
                )
                cand_id = _dub_job_id(video["path"], srt_path, backend, voice)
                job = _read_dub_job(cand_id)
                if job and job.get("status") == "done" and _dubbed_video_file(cand_id):
                    dubbed_job_id = cand_id

        censored_job_id = None
        if _censor_enabled():
            menu.append(
                {
                    "title": "Версия без мата",
                    "playlist_url": f"{request.host_url}censor_local?path={encoded_path}",
                }
            )
            cand_id = _censor_job_id(video["path"])
            cjob = _read_censor_job(cand_id)
            if cjob and cjob.get("status") == "done" and _censored_video_file(cand_id):
                censored_job_id = cand_id

        response_template["channels"].append(
            create_channel_item(
                title=video["title"],
                icon=url_for("resources", res="film.png", _external=True),
                description=f"Путь: {video['relative_path']}",
                stream_url=f"{request.host_url}serve_local_video?path={encoded_path}",
                menu=menu,
            )
        )

        if dubbed_job_id:
            backend, _voice = _dub_backend_voice()
            response_template["channels"].append(
                create_channel_item(
                    title=f"{video['title']} — с озвучкой ({backend})",
                    icon=url_for("resources", res="film.png", _external=True),
                    description=f"Русская озвучка по субтитрам: {video['relative_path']}",
                    stream_url=f"{request.host_url}serve_dubbed_video?job={dubbed_job_id}",
                )
            )

        if censored_job_id:
            response_template["channels"].append(
                create_channel_item(
                    title=f"{video['title']} — без мата",
                    icon=url_for("resources", res="film.png", _external=True),
                    description=f"Нецензурная лексика заглушена: {video['relative_path']}",
                    stream_url=f"{request.host_url}serve_censored_video?job={censored_job_id}",
                )
            )

    return jsonify(response_template)


@app.route("/serve_local_video", strict_slashes=False)
def serve_local_video():
    """Serve local video file"""
    try:
        file_path = base64.b64decode(request.args.get("path").replace(" ", "+")).decode()

        # Проверяем, что файл находится в разрешенной директории
        is_allowed = False
        for allowed_dir in config.LOCAL_VIDEO_DIRS:
            if file_path.startswith(allowed_dir):
                is_allowed = True
                break

        if not is_allowed or not os.path.exists(file_path):
            return "File not found or access denied", 404

        # Определяем MIME-тип
        mime_type, _ = mimetypes.guess_type(file_path)
        if not mime_type:
            mime_type = "video/mp4"  # Дефолтный тип

        file_size = os.path.getsize(file_path)
        range_header = request.headers.get("Range", None)

        if range_header:
            # Обработка запроса на частичную загрузку
            from werkzeug.http import parse_range_header

            range_obj = parse_range_header(range_header, file_size)
            if range_obj is None:
                return "Invalid range header", 416

            ranges = range_obj.ranges
            if len(ranges) != 1:
                return "Multiple ranges not supported", 416

            start, end = ranges[0]
            # Если end не указан, устанавливаем его как конец файла
            if end is None:
                end = file_size - 1

            if start >= file_size or end >= file_size:
                return "Range not satisfiable", 416

            length = end - start + 1

            def generate():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk_size = min(8192, remaining)
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        yield chunk
                        remaining -= len(chunk)

            response = Response(generate(), status=206, mimetype=mime_type)
            response.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            response.headers["Content-Length"] = length
            response.headers["Accept-Ranges"] = "bytes"
            return response

        # Полная загрузка файла с поддержкой range requests
        response = send_file(
            file_path, mimetype=mime_type, as_attachment=False, conditional=True
        )
        response.headers["Accept-Ranges"] = "bytes"
        return response

    except Exception as e:
        print(f"Error serving local video: {e}")
        import traceback

        traceback.print_exc()
        return "Internal server error", 500


# --- Русская озвучка субтитров (Silero/MMS; воркер см. tts_dub.py) ---
# Синтез идёт отдельным процессом на интерпретаторе TTS_PYTHON (с torch):
# в venv портала torch может отсутствовать (Python 3.14), воркер — как htorrent.

def _dub_enabled():
    return bool(getattr(config, "ENABLE_TTS_DUB", False))


def _dub_backend_voice():
    backend = getattr(config, "TTS_BACKEND", "silero")
    voice = getattr(config, "TTS_VOICE", "") or ("xenia" if backend == "silero" else "")
    return backend, voice


def _dub_work_dir():
    return Path(getattr(config, "DUB_WORK_DIR", "dub_output"))


def _allowed_local_path(file_path):
    try:
        resolved = Path(file_path).resolve()
    except Exception:
        return False
    for d in config.LOCAL_VIDEO_DIRS:
        try:
            base = Path(os.path.expanduser(d)).resolve()
        except Exception:
            continue
        if resolved == base or resolved.is_relative_to(base):
            return True
    return False


def _find_sibling_srt(video_path):
    p = Path(video_path)
    for suffix in (".ru.srt", ".srt", ".russian.srt"):
        cand = p.with_name(p.stem + suffix)
        if cand.exists():
            return str(cand)
    for cand in sorted(p.parent.glob(p.stem + ".*.srt")):
        return str(cand)
    return None


def _dub_job_id(video_path, srt_path, backend, voice):
    st_v = Path(video_path).stat()
    st_s = Path(srt_path).stat()
    key = (f"{video_path}|{srt_path}|{st_v.st_size}|{int(st_v.st_mtime)}"
           f"|{st_s.st_size}|{int(st_s.st_mtime)}|{backend}|{voice}")
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def _read_dub_job(job_id):
    f = _dub_work_dir() / job_id / "job.json"
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None


def _dubbed_video_file(job_id):
    d = _dub_work_dir() / job_id
    if not d.is_dir():
        return None
    for f in sorted(d.glob("*_dub_*")):
        if f.suffix.lower() in (".mp4", ".mkv", ".m4v", ".mov"):
            return f
    return None


def _start_dub_job(video_path, srt_path):
    """Идемпотентный запуск: job_id детерминирован, готовый/живой джоб не перезапускается."""
    backend, voice = _dub_backend_voice()
    job_id = _dub_job_id(video_path, srt_path, backend, voice)
    job_dir = _dub_work_dir() / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    job = _read_dub_job(job_id)
    if job:
        if job.get("status") == "done":
            return job_id, "ready", job
        fresh = time.time() - job.get("updated_at", 0) < 6 * 3600
        if job.get("status") in ("synth", "mux", "queued") and fresh:
            return job_id, "running", job

    queued = {"status": "queued", "stage": "queued", "updated_at": time.time(),
              "backend": backend, "voice": voice,
              "srt": str(srt_path), "video": str(video_path)}
    (job_dir / "job.json").write_text(
        json.dumps(queued, ensure_ascii=False, indent=2), encoding="utf-8")

    tts_python = getattr(config, "TTS_PYTHON", "") or sys.executable
    root = Path(__file__).parent
    cmd = [tts_python, str(root / "tts_dub.py"),
           "--srt", str(srt_path), "--job-dir", str(job_dir),
           "--video", str(video_path), "--backend", backend, "--voice", voice,
           "--stress-file", str(root / "stress_overrides.txt")]
    log = open(job_dir / "worker.log", "ab")
    subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True, cwd=str(root))
    return job_id, "started", queued


@app.route("/dub_local", strict_slashes=False)
@auth_required
def dub_local():
    """Меню локального видео: стартовать/проверить озвучку по соседнему .srt."""
    try:
        file_path = base64.b64decode(
            request.args.get("path", "").replace(" ", "+")).decode()
    except Exception:
        return jsonify({"notify": "Некорректный путь", "cmd": "back();"}), 400
    if not _allowed_local_path(file_path) or not os.path.exists(file_path):
        return jsonify({"notify": "Файл не найден", "cmd": "back();"}), 404
    if not _dub_enabled():
        return jsonify({"notify": "Озвучка выключена в config.py (ENABLE_TTS_DUB)",
                        "cmd": "back();"})
    srt_path = _find_sibling_srt(file_path)
    if not srt_path:
        return jsonify({"notify": "Рядом с видео нет субтитров (.srt)",
                        "cmd": "back();"})

    backend, _voice = _dub_backend_voice()
    _job_id, state, job = _start_dub_job(file_path, srt_path)
    if state == "ready":
        msg = "Озвучка уже готова — версия с озвучкой в списке локальных видео"
    elif state == "running":
        done, total = job.get("done_cues", 0), job.get("total_cues", 0)
        progress = f": реплик {done}/{total}" if total else ""
        msg = f"Озвучка ({backend}) уже генерируется{progress}"
    else:
        msg = (f"Запущена озвучка ({backend}) по субтитрам. "
               "Когда будет готова — в списке появится версия с озвучкой")
    return jsonify({"notify": msg, "cmd": "back();"})


@app.route("/dub_status", strict_slashes=False)
@auth_required
def dub_status():
    job_id = request.args.get("job", "")
    job = _read_dub_job(job_id) if re.fullmatch(r"[a-f0-9]{16}", job_id or "") else None
    if not job:
        return jsonify({"error": "job not found"}), 404
    return jsonify(job)


@app.route("/serve_dubbed_video", strict_slashes=False)
def serve_dubbed_video():
    """Видео с русской озвучкой (mux из воркера). Без auth — как serve_local_video,
    поток тянет плеер приставки."""
    job_id = request.args.get("job", "")
    f = _dubbed_video_file(job_id) if re.fullmatch(r"[a-f0-9]{16}", job_id or "") else None
    if not f:
        return "Dubbed video not ready", 404
    mime_type, _ = mimetypes.guess_type(str(f))
    return send_file(str(f), mimetype=mime_type or "video/mp4",
                     as_attachment=False, conditional=True)


@app.route("/serve_dub_audio", strict_slashes=False)
def serve_dub_audio():
    job_id = request.args.get("job", "")
    if not re.fullmatch(r"[a-f0-9]{16}", job_id or ""):
        return "Bad job id", 400
    f = _dub_work_dir() / job_id / "audio.m4a"
    if not f.exists():
        return "Dub audio not ready", 404
    return send_file(str(f), mimetype="audio/mp4",
                     as_attachment=False, conditional=True)


# --- Версия без мата (Whisper-цензор аудиодорожки; воркер см. censor.py) ---
# Транскрипция идёт внешним процессом (CENSOR_PYTHON, по умолчанию TTS_PYTHON):
# сабам доверять нельзя (мат там часто запикан), поэтому тайминги берутся
# из самой дорожки по словам Whisper'а, глушится только матное слово.

def _censor_enabled():
    return bool(getattr(config, "ENABLE_CENSOR", False))


def _censor_python():
    return (getattr(config, "CENSOR_PYTHON", "") or getattr(config, "TTS_PYTHON", "")
            or sys.executable)


def _censor_work_dir():
    return Path(getattr(config, "CENSOR_WORK_DIR", "censor_output"))


def _profanity_digest():
    f = Path(__file__).parent / "profanity.txt"
    return hashlib.sha1(f.read_bytes()).hexdigest()[:8] if f.exists() else "builtin"


def _censor_job_id(video_path):
    st = Path(video_path).stat()
    key = (f"{video_path}|{st.st_size}|{int(st.st_mtime)}"
           f"|{getattr(config, 'CENSOR_MODEL', 'small')}"
           f"|{getattr(config, 'CENSOR_LANGUAGE', '')}"
           f"|{getattr(config, 'CENSOR_PAD_SEC', 0.15)}|{_profanity_digest()}")
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def _read_censor_job(job_id):
    f = _censor_work_dir() / job_id / "job.json"
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None


def _censored_video_file(job_id):
    d = _censor_work_dir() / job_id
    if not d.is_dir():
        return None
    for f in sorted(d.glob("*_clean.*")):
        if f.suffix.lower() in (".mp4", ".mkv", ".m4v", ".mov"):
            return f
    return None


def _start_censor_job(video_path):
    """Идемпотентно, как _start_dub_job: job_id детерминирован, живой джоб не перезапускается."""
    job_id = _censor_job_id(video_path)
    job_dir = _censor_work_dir() / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    job = _read_censor_job(job_id)
    if job:
        if job.get("status") == "done":
            return job_id, "ready", job
        fresh = time.time() - job.get("updated_at", 0) < 6 * 3600
        if job.get("status") in ("transcribe", "mux", "queued") and fresh:
            return job_id, "running", job

    queued = {"status": "queued", "stage": "queued", "updated_at": time.time(),
              "model": getattr(config, "CENSOR_MODEL", "small"),
              "video": str(video_path)}
    (job_dir / "job.json").write_text(
        json.dumps(queued, ensure_ascii=False, indent=2), encoding="utf-8")

    root = Path(__file__).parent
    cmd = [_censor_python(), str(root / "censor.py"),
           "--video", str(video_path), "--job-dir", str(job_dir),
           "--model", str(getattr(config, "CENSOR_MODEL", "small")),
           "--backend", str(getattr(config, "CENSOR_BACKEND", "auto")),
           "--pad", str(getattr(config, "CENSOR_PAD_SEC", 0.15)),
           "--profanity-file", str(root / "profanity.txt")]
    if getattr(config, "CENSOR_LANGUAGE", ""):
        cmd += ["--language", str(config.CENSOR_LANGUAGE)]
    srt_path = _find_sibling_srt(video_path)  # только fallback, если Whisper недоступен
    if srt_path:
        cmd += ["--srt", srt_path]
    log = open(job_dir / "worker.log", "ab")
    subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True, cwd=str(root))
    return job_id, "started", queued


@app.route("/censor_local", strict_slashes=False)
@auth_required
def censor_local():
    """Меню локального видео: стартовать/проверить версию без мата."""
    try:
        file_path = base64.b64decode(
            request.args.get("path", "").replace(" ", "+")).decode()
    except Exception:
        return jsonify({"notify": "Некорректный путь", "cmd": "back();"}), 400
    if not _allowed_local_path(file_path) or not os.path.exists(file_path):
        return jsonify({"notify": "Файл не найден", "cmd": "back();"}), 404
    if not _censor_enabled():
        return jsonify({"notify": "Цензор выключен в config.py (ENABLE_CENSOR)",
                        "cmd": "back();"})

    _job_id, state, job = _start_censor_job(file_path)
    if state == "ready":
        msg = (f"Версия без мата уже готова (мьютов: {job.get('mutes', 0)}) — "
               "строка «без мата» в списке локальных видео")
    elif state == "running":
        done, total = job.get("done_sec"), job.get("total_sec")
        progress = f": распознано {int(done)}/{int(total)} сек" if done and total else ""
        msg = f"Цензор уже работает (этап {job.get('stage')}){progress}"
    else:
        msg = ("Запущена обработка без мата: Whisper слушает дорожку "
               "(первый раз долго — качает модель). Когда будет готова — "
               "в списке появится версия без мата")
    return jsonify({"notify": msg, "cmd": "back();"})


@app.route("/censor_status", strict_slashes=False)
@auth_required
def censor_status():
    job_id = request.args.get("job", "")
    job = _read_censor_job(job_id) if re.fullmatch(r"[a-f0-9]{16}", job_id or "") else None
    if not job:
        return jsonify({"error": "job not found"}), 404
    return jsonify(job)


@app.route("/serve_censored_video", strict_slashes=False)
def serve_censored_video():
    """Видео без мата (mux из воркера цензора). Без auth — как serve_dubbed_video."""
    job_id = request.args.get("job", "")
    f = _censored_video_file(job_id) if re.fullmatch(r"[a-f0-9]{16}", job_id or "") else None
    if not f:
        return "Censored video not ready", 404
    mime_type, _ = mimetypes.guess_type(str(f))
    return send_file(str(f), mimetype=mime_type or "video/mp4",
                     as_attachment=False, conditional=True)


@app.route("/tracker/process_item", strict_slashes=False)
def process_tracker_item():
    try:
        if request.args.get("id"):
            return handle_topic(request.args.get("id"))
        elif request.args.get("kp_id"):
            return handle_tracker_search(request.args.get("kp_id"))
    except (ConnectionError, ValueError) as e:
        return jsonify({"notify": f"Rutracker недоступен: {e}", "cmd": "back();"}), 502
    except Exception as e:
        print(f"tracker error: {e}")
        return jsonify({"notify": "Ошибка Rutracker, попробуйте позже", "cmd": "back();"}), 502


def resolve_titles(kp_id):
    """(en_title, rus_title) из кэша /search или напрямую из Kinopoisk API.

    Маппинг в app_state переживает не всё (прямые заходы, закладки, другой
    клиент) — без fallback любой провайдер падал с AttributeError на None.
    Найденное кэшируется обратно в app_state.
    """
    key = str(kp_id)
    en = app_state.get("kp_id_to_title", {}).get(key)
    rus = app_state.get("kp_id_to_title_rus", {}).get(key)
    if en or rus:
        return en, rus
    try:
        data = VideoBalancersApi.VideoBalancersApi().get_by_id(key)
    except Exception as e:
        print(f"kinopoisk lookup failed for {key}: {e}")
        return None, None
    if not data:
        return None, None
    year = data.get("year") or ""
    en = (f"{data.get('nameOriginal') or ''} {year}".strip() or None)
    rus = (f"{data.get('nameRu') or ''} {year}".strip() or None)
    if en:
        app_state.setdefault("kp_id_to_title", {})[key] = en
    if rus:
        app_state.setdefault("kp_id_to_title_rus", {})[key] = rus
    try:
        save_app_state()
    except Exception as e:
        print(f"save_app_state failed: {e}")
    return en, rus


def _make_tracker():
    """Создать Rutracker-клиент с настройками из config."""
    tracker_url = getattr(config, "RUTRACKER_URL", "https://rutracker.net/")
    if getattr(config, "RUTRACKER_PROXY", ""):
        return RutrackerApi.Rutracker(
            config.RUTRACKER_USERNAME,
            config.RUTRACKER_PASSWORD,
            tracker_url,
            proxies={"http": config.RUTRACKER_PROXY, "https": config.RUTRACKER_PROXY},
        )
    return RutrackerApi.Rutracker(
        config.RUTRACKER_USERNAME,
        config.RUTRACKER_PASSWORD,
        tracker_url,
    )


def handle_tracker_search(kp_id: int):
    def prioritize_hd_content(title):
        """Определение приоритета HD контента"""
        hd_priority = {
            "1080p": 3,  # Высший приоритет
            "720p": 2,
            "hdrip": 2,
            "bdrip": 2,
            "web-dl": 2,
            "hdtv": 1,
        }

        for quality, priority in hd_priority.items():
            if quality in title.lower():
                return priority

        return 0

    search_data = load_json("templates/search_result_page.json")
    en_title, _ = resolve_titles(kp_id)
    if not en_title:
        return jsonify({"notify": "Не нашёл название: обновите поиск", "cmd": "back();"}), 404
    title = (
        en_title
        .replace(")", "")
        .replace("(", "")[:-1]
        + "*"
    )

    tracker = _make_tracker()
    search_items = tracker.search(title)
    filtered_items = []
    for item in search_items:
        item_title = item[1].lower()
        item_category = item[0].lower()

        if not any(keyword in item_category for keyword in ["кино", "фильм", "сериал"]):
            continue

        if any(keyword in item_title for keyword in ["4k", "uhd", "2160p"]):
            continue

        quality_score = prioritize_hd_content(item_title)

        filtered_items.append({"item": item, "quality_score": quality_score})

    # Сортировка по качеству (лучшие HD версии первыми)
    filtered_items.sort(key=lambda x: x["quality_score"], reverse=True)

    # Добавление в результат
    for filtered in filtered_items:
        item = filtered["item"]
        description = f"Категория: {item[0]}\nРазмер: {tracker._convert_size_inverted(item[3])}\nСиды: {item[4]}\nЛичи: {item[5]}"
        search_data["channels"].append(
            create_channel_item(
                title=item[1],
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                playlist_url=f"{request.host_url}tracker/process_item?id={item[2]}",
            )
        )
    return jsonify(search_data)


def handle_topic(topic_id: int):
    search_data = load_json("templates/search_result_page.json")
    tracker = _make_tracker()
    magnet = tracker.get_magnet_link(topic_id)
    description = tracker.get_info(topic_id)
    video_codecs = re.findall(r"(?:Формат\s+)?[Вв]идео\s*:\s*(.+)", description)
    audio_tracks = re.findall(
        r"^(Аудио\s*#?\s*(?:\d+\s*:)?\s*.+)$", description, flags=re.MULTILINE
    )
    if len(video_codecs) > 0:
        video_codecs = video_codecs[-1].replace("\n", "").strip()
        match = re.match(r"^(\S+)(\s+)?", video_codecs)
        if match:
            first_word = match.group(1)
            if re.search(r"[\u0400-\u04FF\u0500-\u052F]", first_word):
                # Remove the first word and any following whitespace
                video_codecs = video_codecs[len(match.group(0)) :]

    if len(audio_tracks) > 0:
        audio_tracks = "<br>".join(
            [item.replace("\n", "").strip() for item in audio_tracks]
        )
    htorrent_raddr = getattr(config, "HTORRENT_RADDR", "http://localhost:1337/")
    htorrent_user = getattr(config, "HTORRENT_USERNAME", "admin")
    htorrent_pass = getattr(config, "HTORRENT_PASSWORD", "myapipassword")
    streams = subprocess.run(
        [
            "htorrent", "info",
            f"-m={magnet}",
            f"-r={htorrent_raddr}",
            f"-u={htorrent_user}",
            f"-p={htorrent_pass}",
        ],
        capture_output=True,
    ).stdout.decode()
    result = []
    lines = streams.strip().split("\n")

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # Look for file entries
        if line.strip().startswith("- path:"):
            # Extract path and get filename
            path_match = re.search(r"path:\s*(.+)", line)
            if path_match:
                path = path_match.group(1).strip()
                # Extract filename (last part after /)
                filename = path.split("/")[-1]

                # Get length from next line
                if i + 1 < len(lines):
                    length_line = lines[i + 1].rstrip()
                    length_match = re.search(r"length:\s*(\d+)", length_line)
                    if length_match:
                        size_bytes = int(length_match.group(1))

                        # Convert to human readable format
                        if size_bytes >= 1024**3:
                            size_human = f"{size_bytes / 1024**3:.2f} GB"
                        elif size_bytes >= 1024**2:
                            size_human = f"{size_bytes / 1024**2:.2f} MB"
                        elif size_bytes >= 1024:
                            size_human = f"{size_bytes / 1024:.2f} KB"
                        else:
                            size_human = f"{size_bytes} B"

                        # Get URL from line after length
                        if i + 2 < len(lines):
                            url_line = lines[i + 2].rstrip()
                            url_match = re.search(r"streamURL:\s*(.+)", url_line)
                            if url_match:
                                url = url_match.group(1).strip()

                                # Add to result
                                result.append(
                                    {
                                        "name": filename,
                                        "size_bytes": size_bytes,
                                        "size_human": size_human,
                                        "url": url,
                                        "original_path": path,  # Optional: include if needed
                                    }
                                )

                                # Skip the next two lines we've already processed
                                i += 2
        i += 1
    for item in result:
        if item["name"].endswith(".srt"):
            continue
        description = f"{item['name']}<br>Видео: {video_codecs}<br>{audio_tracks}<br>Размер: {item['size_human']}\n"
        # Поток отдаём через htorrent_stream по id: ссылку gateway нельзя
        # передавать в query (двойное декодирование ломает magnet).
        streams = app_state.setdefault("htorrent_streams", {})
        if len(streams) > 500:
            streams.clear()
        hid = hashlib.md5(item["url"].encode()).hexdigest()[:12]
        streams[hid] = item["url"]
        search_data["channels"].append(
            create_channel_item(
                title=item["name"],
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                stream_url=f"{request.host_url}htorrent_stream?id={hid}",
            )
        )
    return jsonify(search_data)


@app.route("/filmach/process_item", strict_slashes=False)
def process_filmach_item():
    if request.args.get("video_url"):
        return handle_filmach_video_url(
            request.args.get("video_url"), request.args.get("format_id")
        )
    elif request.args.get("kp_id"):
        return handle_filmach_search(request.args.get("kp_id"))


def handle_filmach_video_url(video_url, format_id=None):
    response_template = load_json("templates/search_result_page.json")
    try:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "cachedir": False,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)

        formats = info.get("formats", []) or []
        if format_id is None:
            m3u8_formats = [
                fmt
                for fmt in formats
                if fmt.get("url")
                and fmt.get("format_id")
                and "m3u8" in str(fmt.get("format_id")).lower()
            ]
            grouped_formats = {}
            for fmt in m3u8_formats:
                key = (
                    int(fmt.get("height") or 0),
                    int(fmt.get("width") or 0),
                    int(fmt.get("fps") or 0),
                    fmt.get("format_note") or "",
                )
                current = grouped_formats.get(key)
                if not current or float(fmt.get("tbr") or 0) > float(
                    current.get("tbr") or 0
                ):
                    grouped_formats[key] = fmt

            playable_formats = sorted(
                grouped_formats.values(),
                key=lambda fmt: (
                    int(fmt.get("height") or 0),
                    int(fmt.get("width") or 0),
                    float(fmt.get("tbr") or 0),
                ),
                reverse=True,
            )

            for fmt in playable_formats:
                height = fmt.get("height")
                width = fmt.get("width")
                fps = fmt.get("fps")
                quality_label = f"{width}p" if width else "Unknown"
                if fps:
                    quality_label += f" {fps}fps"
                if fmt.get("format_note"):
                    quality_label += f" {fmt['format_note']}"

                description = f"{quality_label}<br>Format: {fmt.get('format_id')}<br>Размер: {fmt.get('filesize', fmt.get('filesize_approx', 0))}"
                response_template["channels"].append(
                    create_channel_item(
                        title=quality_label,
                        icon=url_for("resources", res="film.png", _external=True),
                        description=description,
                        playlist_url=(
                            f"{request.host_url}filmach/process_item?video_url={quote_plus(video_url)}"
                            f"&format_id={quote_plus(str(fmt['format_id']))}"
                        ),
                    )
                )
            if not playable_formats:
                response_template.update(
                    {
                        "notify": "Не удалось найти доступные m3u8-форматы для этого видео.",
                        "cmd": "back();",
                    }
                )
            return jsonify(response_template)

        chosen_format = next(
            (fmt for fmt in formats if str(fmt.get("format_id")) == str(format_id)),
            None,
        )
        if not chosen_format:
            response_template.update(
                {"notify": "Выбранный формат не найден.", "cmd": "back();"}
            )
            return jsonify(response_template)

        stream_url = chosen_format.get("url")
        if not stream_url:
            response_template.update(
                {
                    "notify": "Не удалось получить URL потока для выбранного качества.",
                    "cmd": "back();",
                }
            )
            return jsonify(response_template)

        title = chosen_format.get("format") or f"{chosen_format.get('height', '?')}p"
        response_template["channels"].append(
            create_channel_item(
                title=f"{title} ({chosen_format.get('format_id')})",
                icon=url_for("resources", res="film.png", _external=True),
                stream_url=maybe_proxy_stream_url(stream_url),
            )
        )
        return jsonify(response_template)
    except Exception as e:
        response_template.update(
            {"notify": f"Ошибка получения видео: {e}", "cmd": "back();"}
        )
        return jsonify(response_template)


@app.route("/stream_proxy", strict_slashes=False)
def stream_proxy():
    target_url = request.args.get("url")
    if not target_url:
        return "Missing url", 400

    target_url = unquote_plus(target_url)
    if not target_url.startswith(("http://", "https://")):
        return "Invalid url", 400

    return _proxy_fetch(target_url)


@app.route("/alloha_stream", strict_slashes=False)
def alloha_stream():
    """Проксирование потока Alloha с перебором зеркал из ' or '."""
    hid = request.args.get("id")
    urls = app_state.get("alloha_streams", {}).get(hid) if hid else None
    if not urls:
        return jsonify({"notify": "Ссылка устарела, выберите качество заново", "cmd": "back();"}), 404
    last_response = None
    for stream_url in urls:
        response = _proxy_fetch(stream_url)
        if response.status_code != 502:
            return response
        last_response = response
    return last_response


@app.route("/image_proxy", strict_slashes=False)
def image_proxy():
    """Отдавать WebP-обложки как JPEG для старых приставок."""
    target_url = request.args.get("url")
    if not target_url or not target_url.startswith(("http://", "https://")):
        return jsonify({"notify": "Некорректная ссылка на изображение", "cmd": "back();"}), 400
    try:
        data, mimetype = _convert_image_cached(target_url)
    except Exception as e:
        return jsonify({"notify": f"Ошибка загрузки обложки: {e}", "cmd": "back();"}), 502
    response = Response(data, mimetype=mimetype)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/htorrent_stream/", strict_slashes=False)
def htorrent_stream():
    """Проксирование потока htorrent по id из app_state.

    Без auth (как stream_proxy): плеер запрашивает поток без box_mac,
    id и так неугодаем, gateway-credentials остаются на сервере.
    Ссылки htorrent уже url-encoded и ломаются при передаче через query
    (двойное декодирование) — поэтому клиент получает только id.
    """
    hid = request.args.get("id")
    streams = app_state.get("htorrent_streams", {})
    target_url = streams.get(hid) if hid else None
    if not target_url:
        return jsonify({"notify": "Ссылка устарела, выберите файл заново", "cmd": "back();"}), 404
    return _proxy_fetch(target_url)


_proxy_threadlocal = threading.local()


class _UpstreamHTTPError(RuntimeError):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


def _retry_call(func, attempts=3, retry_statuses=(500, 502, 503, 504), delay=0.4):
    """Повторить сетевой запрос 2-3 раза перед показом ошибки."""
    last_error = None
    for attempt in range(attempts):
        try:
            result = func()
        except Exception as e:
            last_error = e
            if attempt + 1 >= attempts:
                raise
            time.sleep(delay * (attempt + 1))
            continue

        if getattr(result, "status_code", 200) in retry_statuses and attempt + 1 < attempts:
            try:
                result.close()
            except Exception:
                pass
            time.sleep(delay * (attempt + 1))
            continue
        return result
    raise last_error or RuntimeError("request failed")


@lru_cache(maxsize=256)
def _convert_image_cached(url):
    """Скачать обложку и при необходимости сконвертировать WebP в JPEG."""
    headers = {}
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        if host == "filmach.tv" or host.endswith(".filmach.tv"):
            headers["Referer"] = "https://filmach.tv/"
    except Exception:
        pass

    def fetch():
        with curl_cffi.Session(impersonate="chrome131") as session:
            return session.get(url, headers=headers, timeout=(10, 60))

    resp = _retry_call(fetch, retry_statuses=(500, 502, 503, 504))
    resp.raise_for_status()
    data = resp.content
    content_type = (resp.headers.get("Content-Type") or "").lower()
    is_webp = "webp" in content_type or url.split("?", 1)[0].lower().endswith(".webp")
    if not is_webp:
        return data, resp.headers.get("Content-Type") or "application/octet-stream"

    process = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "image2pipe",
            "-i",
            "pipe:0",
            "-vframes",
            "1",
            "-f",
            "mjpeg",
            "-q:v",
            "4",
            "pipe:1",
        ],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    if process.returncode != 0 or not process.stdout:
        error = process.stderr.decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"webp conversion failed: {error}")
    return process.stdout, "image/jpeg"


def _is_filmach_cdn(url):
    """CDN Filmach/Alloha проверяет UA/TLS-отпечаток и отдаёт 403/410."""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    domains = ("interkh.com", "userplay.live", "play-revers.live", "stravers.live")
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def _filmach_cdn_get(url, range_header=None):
    """Запрос к CDN Filmach/Alloha через curl_cffi с браузерным TLS-отпечатком."""
    session = getattr(_proxy_threadlocal, "session", None)
    if session is None:
        session = curl_cffi.Session(impersonate="chrome131")
        _proxy_threadlocal.session = session
    if "interkh.com" in url:
        referer = "https://filmach.tv/"
    else:
        referer = "https://player.filmach.tv/"
    headers = {"Referer": referer, "Origin": referer.rstrip("/")}
    if range_header:
        headers["Range"] = range_header
    return session.get(url, headers=headers, stream=True, timeout=(5, 30))


def _proxy_error(message):
    response = jsonify({"notify": f"Ошибка прокси: {message}", "cmd": "back();"})
    response.status_code = 502
    return response


def _stream_proxy_url(abs_url):
    """URL сегмента/плейлиста через /stream_proxy с хвостовым расширением."""
    proxied = f"{request.host_url}stream_proxy?url={quote_plus(abs_url)}"
    # ffmpeg с allowed_segment_extensions отбраковывает сегменты, у URL которых
    # нет whitelisted-расширения: у /stream_proxy путь без расширения, а .ts
    # цели закодирован внутри query. Дублируем расширение хвостовым параметром
    # (серверу он не нужен, плеер последний суффикс видит последним).
    base_name = urlparse(abs_url).path.rsplit("/", 1)[-1]
    ext = base_name.rsplit(".", 1)[-1].lower() if "." in base_name else ""
    if ext and ext.isalnum() and len(ext) <= 5:
        proxied += f"&seg_ext=.{ext}"
    return proxied


def _proxy_fetch(target_url, hls_filter=None):
    range_header = request.headers.get("Range")
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-us,en;q=0.5",
        "Sec-Fetch-Mode": "navigate",
        "Connection": "keep-alive",
        "Cookie": "tstc=p",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
    }
    if range_header:
        headers["Range"] = range_header

    # htorrent gateway требует basic-auth; клиент (ТВ) её не передаст,
    # поэтому подставляем credentials на стороне портала.
    try:
        from urllib.parse import urlparse as _urlparse

        _raddr_host = _urlparse(
            getattr(config, "HTORRENT_RADDR", "http://localhost:1337/")
        ).netloc
        if _raddr_host and _urlparse(target_url).netloc == _raddr_host:
            _user = getattr(config, "HTORRENT_USERNAME", "admin")
            _pass = getattr(config, "HTORRENT_PASSWORD", "myapipassword")
            headers["Authorization"] = (
                "Basic "
                + base64.b64encode(f"{_user}:{_pass}".encode()).decode()
            )
    except Exception as e:
        print(f"htorrent auth header error: {e}")

    if "okcdn" in target_url:
        print(target_url.split("https://")[-1].split("/")[0])
        headers["Host"] = target_url.split("https://")[-1].split("/")[0]
    def fetch_upstream():
        if _is_filmach_cdn(target_url):
            return _filmach_cdn_get(target_url, range_header)
        return requests.get(
            target_url, headers=headers, stream=True, timeout=(5, 30)
        )

    def open_upstream():
        resp = _retry_call(fetch_upstream, retry_statuses=(500, 502, 503, 504))
        if resp.status_code >= 400:
            code = resp.status_code
            try:
                resp.close()
            except Exception:
                pass
            raise _UpstreamHTTPError(code)
        return resp

    resp = None
    chunks = None
    first_chunk = None
    text = None
    is_playlist = ".m3u8" in target_url.lower()
    content_type = "application/octet-stream"

    for attempt in range(3):
        try:
            resp = open_upstream()
            content_type = resp.headers.get("Content-Type", "application/octet-stream")
            if ".m3u8" in target_url.lower() or "mpegurl" in content_type.lower():
                is_playlist = True
                # curl_cffi с stream=True не заполняет .content/.text — читаем явно.
                text = b"".join(resp.iter_content(chunk_size=8192)).decode(
                    "utf-8", errors="ignore"
                )
            else:
                is_playlist = False
                chunks = resp.iter_content(chunk_size=8192)
                first_chunk = next((chunk for chunk in chunks if chunk), None)
            break
        except _UpstreamHTTPError as e:
            if e.status < 500 or attempt >= 2:
                return _proxy_error(e)
            time.sleep(0.4 * (attempt + 1))
        except Exception as e:
            if attempt >= 2:
                return _proxy_error(e)
            time.sleep(0.4 * (attempt + 1))

    if is_playlist:
        if hls_filter:
            text = hls_filter(text)
        result_lines = []

        def proxy_uri(match):
            raw_uri = match.group(1).strip()
            abs_uri = urljoin(target_url, raw_uri)
            if abs_uri.startswith(("http://", "https://")):
                abs_uri = _stream_proxy_url(abs_uri)
            return f'URI="{abs_uri}"'

        for line in text.splitlines(True):
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                abs_url = urljoin(target_url, stripped)
                if abs_url.startswith(("http://", "https://")):
                    abs_url = _stream_proxy_url(abs_url)
                result_lines.append(abs_url + ("\n" if line.endswith("\n") else ""))
            else:
                # Помимо отдельных сегментов, в HLS бывают ссылки внутри
                # тегов: аудиодорожки/субтитры (#EXT-X-MEDIA URI=...),
                # ключи шифрования (#EXT-X-KEY URI=...).
                result_lines.append(
                    re.sub(r'URI="([^"]+)"', proxy_uri, line)
                )

        response = Response("".join(result_lines), status=200, mimetype=content_type)
        response.headers["Accept-Ranges"] = resp.headers.get("Accept-Ranges", "bytes")
        return response

    def generate():
        if first_chunk:
            yield first_chunk
        for chunk in chunks:
            if chunk:
                yield chunk

    response = Response(
        stream_with_context(generate()), status=resp.status_code, mimetype=content_type
    )
    if resp.headers.get("Content-Length"):
        response.headers["Content-Length"] = resp.headers.get("Content-Length")
    if resp.headers.get("Content-Range"):
        response.headers["Content-Range"] = resp.headers.get("Content-Range")
    response.headers["Accept-Ranges"] = resp.headers.get("Accept-Ranges", "bytes")
    return response


def handle_filmach_search(kp_id):
    search_data = load_json("templates/search_result_page.json")
    _, rus_title = resolve_titles(kp_id)
    if not rus_title:
        return jsonify({"notify": "Не нашёл название: обновите поиск", "cmd": "back();"}), 404
    title = (
        rus_title
        .replace(")", "")
        .replace("(", "")
    )
    client = FilmachRutube.FilmachRutube()
    search_result = client.search(title)
    for item in search_result[:30]:
        description = f'<img style="float: left; padding-right: 15px; height: 40%; width: auto" src="{image_url_for_client(item["thumbnail_url"])}"><br>{item["title"]}'
        search_data["channels"].append(
            create_channel_item(
                title=item["title"],
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                playlist_url=f"{request.host_url}filmach/process_item?video_url={item["video_url"]}",
            )
        )
    return jsonify(search_data)


@app.route("/filmachtv/process_item", strict_slashes=False)
def process_filmachtv_item():
    kp_id = request.args.get("kp_id")
    if not kp_id:
        return jsonify({"notify": "Не указан Kinopoisk ID", "cmd": "back();"}), 400
    return handle_filmachtv(
        kp_id,
        request.args.get("season"),
        request.args.get("episode"),
        player=request.args.get("player"),
        audio=request.args.get("audio"),
    )


@app.route("/filmachtv/stream", strict_slashes=False)
def filmachtv_stream():
    """Прокси master-плейлиста с фильтром по выбранному качеству."""
    master_url = request.args.get("url")
    if not master_url or not master_url.startswith(("http://", "https://")):
        return jsonify({"notify": "Некорректная ссылка на поток", "cmd": "back();"}), 400
    height = request.args.get("height")
    # Фильтр нужен всегда: без высоты он только схлопывает зеркальные дубли
    # (failover-варианты на x-bc у нас недоступны и плеер выбирает именно их)
    # и урезает аудиорендишены до DEFAULT (иначе плеер пробирует все
    # дорожки группы на каждом seek; ?audio=all — вернуть все, ?audio=rus2 —
    # конкретную дорожку по NAME).
    audio = request.args.get("audio") or "default"
    hls_filter = lambda text: FilmachTvApi.filter_master_playlist(text, height, audio)
    return _proxy_fetch(master_url, hls_filter=hls_filter)


def _filmachtv_item_url(kp_id, season=None, episode=None, player=None, audio=None):
    url = f"{request.host_url}filmachtv/process_item?kp_id={quote_plus(str(kp_id))}"
    if season:
        url += f"&season={quote_plus(str(season))}"
    if episode:
        url += f"&episode={quote_plus(str(episode))}"
    if player:
        url += f"&player={quote_plus(str(player))}"
    if audio is not None:
        url += f"&audio={quote_plus(str(audio))}"
    return url


def _filmachtv_poster(item):
    poster = item.get("poster") or item.get("posterRemote") or ""
    if poster.startswith("/"):
        poster = f"https://filmach.tv{poster}"
    return image_url_for_client(poster)


def _filmachtv_episode(playlist, season, episode):
    for season_item in (playlist or {}).get("seasons", []):
        if str(season_item.get("season")) != str(season):
            continue
        for episode_item in season_item.get("episodes", []):
            if str(episode_item.get("episode")) == str(episode):
                return episode_item
    return None


def _filmachtv_season_number(season_item):
    try:
        return int(season_item.get("season") or 0)
    except (TypeError, ValueError):
        return 0


def _alloha_quality_label(value):
    text = str(value)
    return f"{text}p" if text.isdigit() else text


def _alloha_url_list(value):
    """Alloha иногда отдаёт несколько зеркал через ' or ' (или списком)."""
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        candidates = value
    else:
        candidates = re.split(r"\s+or\s+", str(value).strip(), flags=re.IGNORECASE)
    urls = []
    for part in candidates:
        part = str(part).strip().replace("\\/", "/")
        if part.startswith(("http://", "https://")) and part not in urls:
            urls.append(part)
    return urls


def handle_filmachtv_alloha(
    client, kp_id, season, episode, response_template, item=None, audio=None
):
    """Фоллбек через Alloha: сезоны из fileList, поток — из headless-плеера."""
    try:
        data = client.get_alloha_data(kp_id, season, episode)
    except Exception as e:
        response_template.update(
            {"notify": f"Ошибка Alloha: {e}", "cmd": "back();"}
        )
        return jsonify(response_template)

    if not data:
        response_template.update(
            {"notify": "Filmach.tv не нашёл этот фильм", "cmd": "back();"}
        )
        return jsonify(response_template)
    if data.get("error"):
        response_template.update(
            {"notify": data["error"], "cmd": "back();"}
        )
        return jsonify(response_template)

    item = item or data.get("item") or {}
    file_list = data.get("file_list") or {}
    poster = _filmachtv_poster(item)
    title = item.get("title") or f"Кинопоиск {kp_id}"
    if item.get("type") == "serial" and season and episode:
        title = f"{title} — {season} сезон, {episode} серия"
    description = (
        f'<img style="float: left; padding-right: 15px" src="{poster}"><br>'
        f"{title}<br>Источник: Alloha"
    )

    if item.get("type") == "serial":
        seasons = FilmachTvApi.alloha_seasons(file_list)
        if not season:
            if not seasons:
                response_template.update(
                    {"notify": "Сезоны Alloha не найдены", "cmd": "back();"}
                )
                return jsonify(response_template)
            for season_number in sorted(seasons):
                response_template["channels"].append(
                    create_channel_item(
                        title=(
                            f"Сезон {season_number} "
                            f"({len(seasons[season_number])} сер.)"
                        ),
                        icon=url_for("resources", res="film.png", _external=True),
                        description=description,
                        playlist_url=_filmachtv_item_url(
                            kp_id, season=season_number, player="alloha"
                        ),
                    )
                )
            return jsonify(response_template)

        try:
            season_number = int(season)
        except (TypeError, ValueError):
            season_number = None
        if not episode:
            episodes = seasons.get(season_number) or []
            if not episodes:
                response_template.update(
                    {"notify": "Сезон Alloha не найден", "cmd": "back();"}
                )
                return jsonify(response_template)
            for episode_number in episodes:
                response_template["channels"].append(
                    create_channel_item(
                        title=f"Серия {episode_number}",
                        icon=url_for("resources", res="film.png", _external=True),
                        description=description,
                        playlist_url=_filmachtv_item_url(
                            kp_id,
                            season=season,
                            episode=episode_number,
                            player="alloha",
                        ),
                    )
                )
            return jsonify(response_template)

    try:
        payload = AllohaBrowser.resolve(data["url"])
    except Exception as e:
        response_template.update(
            {"notify": f"Alloha не отдал поток: {e}", "cmd": "back();"}
        )
        return jsonify(response_template)

    sources = payload.get("hlsSource") or []
    if not sources:
        response_template.update(
            {"notify": "Alloha не вернул HLS-поток", "cmd": "back();"}
        )
        return jsonify(response_template)

    def add_audio_choice(index, source):
        audio_label = source.get("label") or f"Аудио {index + 1}"
        qualities = source.get("quality") or {}
        response_template["channels"].append(
            create_channel_item(
                title=f"Озвучка: {audio_label}",
                icon=url_for("resources", res="film.png", _external=True),
                description=(
                    f"{description}<br>Качеств: {len(qualities)}"
                ),
                playlist_url=_filmachtv_item_url(
                    kp_id,
                    season=season,
                    episode=episode,
                    player="alloha",
                    audio=index,
                ),
            )
        )

    if audio is None or str(audio).strip() == "":
        for index, source in enumerate(sources):
            add_audio_choice(index, source)
        return jsonify(response_template)

    try:
        audio_index = int(audio)
    except (TypeError, ValueError):
        audio_index = None
    if audio_index is None or not 0 <= audio_index < len(sources):
        response_template.update(
            {"notify": "Озвучка Alloha не найдена", "cmd": "back();"}
        )
        return jsonify(response_template)

    source = sources[audio_index]
    audio_label = source.get("label") or f"Аудио {audio_index + 1}"
    qualities = source.get("quality") or {}
    description += f"<br>Озвучка: {audio_label}"

    subtitles = []
    for track in payload.get("tracks") or []:
        if track.get("kind") != "captions":
            continue
        track_urls = _alloha_url_list(track.get("src"))
        if track_urls:
            subtitles.append(
                [
                    track.get("label") or "Субтитры",
                    maybe_proxy_stream_url(track_urls[0]),
                ]
            )

    seen_urls = set()
    stream_map = app_state.setdefault("alloha_streams", {})
    if len(stream_map) > 500:
        stream_map.clear()

    def quality_number(item):
        match = re.search(r"\d+", str(item[0]))
        return int(match.group()) if match else 0

    for quality, raw_stream in sorted(
        qualities.items(), key=quality_number, reverse=True
    ):
        stream_urls = _alloha_url_list(raw_stream)
        if not stream_urls:
            continue
        stream_key = tuple(stream_urls)
        if stream_key in seen_urls:
            continue
        seen_urls.add(stream_key)
        hid = hashlib.md5("|".join(stream_urls).encode()).hexdigest()[:12]
        stream_map[hid] = stream_urls
        response_template["channels"].append(
            create_channel_item(
                title=f"{title} — {_alloha_quality_label(quality)}",
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                stream_url=f"{request.host_url}alloha_stream?id={hid}",
                subtitles=subtitles or None,
            )
        )

    if not seen_urls:
        response_template.update(
            {"notify": "Alloha не вернул доступных качеств", "cmd": "back();"}
        )
    return jsonify(response_template)


def handle_filmachtv(kp_id, season=None, episode=None, player=None, audio=None):
    response_template = load_json("templates/search_result_page.json")
    client = FilmachTvApi.FilmachTvApi()
    playback = None
    if player != "alloha":
        try:
            playback = client.get_playback(kp_id, season, episode)
        except Exception as e:
            print(f"filmachtv collaps error: {e}")

    if not playback or playback.get("error"):
        # Collaps недоступен — пробуем Alloha.
        return handle_filmachtv_alloha(
            client,
            kp_id,
            season,
            episode,
            response_template,
            item=(playback or {}).get("item"),
            audio=audio,
        )

    item = playback.get("item") or {}
    playlist = playback.get("playlist") or {}
    seasons = sorted(
        playlist.get("seasons") or [],
        key=_filmachtv_season_number,
    )
    poster = _filmachtv_poster(item)
    title = item.get("title") or f"Кинопоиск {kp_id}"
    description = (
        f'<img style="float: left; padding-right: 15px" src="{poster}"><br>'
        f"{title}"
    )

    if item.get("type") == "serial" and not season:
        if not seasons:
            response_template.update(
                {"notify": "Сезоны не найдены", "cmd": "back();"}
            )
            return jsonify(response_template)
        for season_item in seasons:
            episodes_count = len(season_item.get("episodes") or [])
            response_template["channels"].append(
                create_channel_item(
                    title=f"Сезон {season_item['season']} ({episodes_count} сер.)",
                    icon=url_for("resources", res="film.png", _external=True),
                    description=description,
                    playlist_url=_filmachtv_item_url(
                        kp_id, season=season_item["season"]
                    ),
                )
            )
        return jsonify(response_template)

    if item.get("type") == "serial" and season and not episode:
        season_item = next(
            (
                season_data
                for season_data in seasons
                if str(season_data.get("season")) == str(season)
            ),
            None,
        )
        if not season_item:
            response_template.update(
                {"notify": "Сезон не найден", "cmd": "back();"}
            )
            return jsonify(response_template)
        for episode_item in season_item.get("episodes", []):
            response_template["channels"].append(
                create_channel_item(
                    title=f"Серия {episode_item['episode']}",
                    icon=url_for("resources", res="film.png", _external=True),
                    description=description,
                    playlist_url=_filmachtv_item_url(
                        kp_id, season=season, episode=episode_item["episode"]
                    ),
                )
            )
        return jsonify(response_template)

    source = playback.get("source") or {}
    if season and episode:
        episode_item = _filmachtv_episode(playlist, season, episode)
        if episode_item:
            title = episode_item.get("title") or title
    hls_url = source.get("hls") or source.get("dash")
    if not hls_url:
        response_template.update(
            {"notify": "Не удалось получить поток", "cmd": "back();"}
        )
        return jsonify(response_template)

    subtitles = [
        [subtitle.get("name") or "Субтитры", subtitle["url"]]
        for subtitle in source.get("cc") or []
        if subtitle.get("url")
    ]
    audio_names = (source.get("audio") or {}).get("names") or []
    if audio_names:
        description += "<br>Аудио: " + ", ".join(audio_names)

    def add_stream(stream_title, stream_url):
        response_template["channels"].append(
            create_channel_item(
                title=stream_title,
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                stream_url=stream_url,
                subtitles=subtitles or None,
            )
        )

    variants = []
    if source.get("hls"):
        try:
            variants = client.get_master_variants(source["hls"])
        except Exception as e:
            print(f"filmachtv variants error: {e}")

    if variants:
        # «Авто» — тоже через filmachtv/stream: портал схлопнет зеркальные
        # failover-варианты и проксирует сегменты (сырой мастер плеер может
        # увести на мертвое с нашего хоста failover-зеркало).
        add_stream(f"{title} — Авто",
                   f"{request.host_url}filmachtv/stream?url={quote_plus(hls_url)}")
        for variant in variants:
            add_stream(
                f"{title} — {variant['height']}p",
                f"{request.host_url}filmachtv/stream?url={quote_plus(hls_url)}"
                f"&height={variant['height']}",
            )
    else:
        add_stream(f"{title} — смотреть", maybe_proxy_stream_url(hls_url))
    return jsonify(response_template)


@app.route("/vkvideo/process_item", strict_slashes=False)
def process_vkvideo_item():
    if request.args.get("video_url"):
        return handle_vkvideo_video_url(
            request.args.get("video_url"), request.args.get("format_id")
        )
    elif request.args.get("kp_id"):
        return handle_vkvideo_search(request.args.get("kp_id"))


def handle_vkvideo_search(kp_id):
    search_data = load_json("templates/search_result_page.json")
    _, rus_title = resolve_titles(kp_id)
    if not rus_title:
        return jsonify({"notify": "Не нашёл название: обновите поиск", "cmd": "back();"}), 404
    title = (
        rus_title
        .replace(")", "")
        .replace("(", "")
    )
    client = VkVideoApi.VkVideoApi()
    search_result = client.search(title)
    for item in search_result[-30:]:
        description = f'<img style="float: left; padding-right: 15px; height: 40%; width: auto" src="{image_url_for_client(item["thumbnail_url"])}"><br>{item["title"]}'
        search_data["channels"].append(
            create_channel_item(
                title=item["title"],
                icon=url_for("resources", res="film.png", _external=True),
                description=description,
                playlist_url=f"{request.host_url}vkvideo/process_item?video_url={item["direct_url"]}",
            )
        )
    return jsonify(search_data)


def handle_vkvideo_video_url(video_url, format_id=None):
    response_template = load_json("templates/search_result_page.json")
    try:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "cachedir": False,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)

        formats = info.get("formats", []) or []

        # If no format_id provided, show available formats to user
        if format_id is None:
            # Group formats by quality (height/resolution)
            grouped_formats = {}
            for fmt in formats:
                # Skip audio-only formats for the quality selection menu
                if (
                    (fmt.get("vcodec") == "none" and fmt.get("acodec") != "none")
                    or "dash" in fmt.get("format_id")
                    or "url" in fmt.get("format_id")
                ):
                    continue

                # Get height (try multiple possible fields)
                height = fmt.get("height") or 0
                if height == 0:
                    # Try to extract from resolution string
                    resolution = fmt.get("resolution", "")
                    if "x" in resolution:
                        height = int(resolution.split("x")[1])

                # Create a quality key
                quality_key = height

                # For HLS formats, use the tbr or format_id to differentiate
                if "hls" in str(fmt.get("format_id", "")).lower():
                    quality_key = f"hls_{height}"
                elif "dash" in str(fmt.get("format_id", "")).lower():
                    quality_key = f"dash_{height}"

                current = grouped_formats.get(quality_key)
                if not current:
                    grouped_formats[quality_key] = fmt
                else:
                    # Prefer formats with higher bitrate or better codec
                    current_tbr = float(current.get("tbr") or 0)
                    fmt_tbr = float(fmt.get("tbr") or 0)
                    if fmt_tbr > current_tbr:
                        grouped_formats[quality_key] = fmt

            # Sort formats by quality (highest first)
            sorted_formats = sorted(
                grouped_formats.values(),
                key=lambda fmt: (
                    int(fmt.get("height") or 0),
                    float(fmt.get("tbr") or 0),
                    fmt.get("vcodec") != "none",  # Video formats first
                ),
                reverse=True,
            )

            # Display available formats to user
            for fmt in sorted_formats:
                height = fmt.get("height") or 0
                width = fmt.get("width") or 0
                fps = fmt.get("fps")
                tbr = fmt.get("tbr")
                format_id_str = fmt.get("format_id", "Unknown")
                vcodec = fmt.get("vcodec", "none")
                acodec = fmt.get("acodec", "none")

                # Build quality label
                if height > 0:
                    quality_label = f"{height}p"
                    if width > 0:
                        quality_label = f"{width}x{height}"
                else:
                    quality_label = "Audio only"

                if fps:
                    quality_label += f" ({fps}fps)"

                if tbr:
                    quality_label += f" - {round(tbr)} kbps"

                # Add codec info
                if vcodec != "none" and "avc" in vcodec.lower():
                    quality_label += " [H.264]"
                elif vcodec != "none" and "vp9" in vcodec.lower():
                    quality_label += " [VP9]"

                if acodec != "none":
                    quality_label += f" + audio"

                description = f"""
                <b>Format:</b> {format_id_str}<br>
                <b>Quality:</b> {quality_label}<br>
                <b>Codec:</b> Video: {vcodec if vcodec != 'none' else 'None'} | Audio: {acodec if acodec != 'none' else 'None'}<br>
                <b>Protocol:</b> {fmt.get('protocol', 'Unknown')}
                """

                response_template["channels"].append(
                    create_channel_item(
                        title=quality_label.strip(),
                        icon=url_for("resources", res="film.png", _external=True),
                        description=description,
                        playlist_url=(
                            f"{request.host_url}vkvideo/process_item?video_url={quote_plus(video_url)}"
                            f"&format_id={quote_plus(str(format_id_str))}"
                        ),
                    )
                )

            if not sorted_formats:
                response_template.update(
                    {
                        "notify": "Не удалось найти доступные форматы для этого видео.",
                        "cmd": "back();",
                    }
                )
            return jsonify(response_template)

        # Format ID provided - stream the selected format
        chosen_format = next(
            (fmt for fmt in formats if str(fmt.get("format_id")) == str(format_id)),
            None,
        )

        if not chosen_format:
            response_template.update(
                {
                    "notify": f'Выбранный формат "{format_id}" не найден.',
                    "cmd": "back();",
                }
            )
            return jsonify(response_template)

        # Get stream URL
        stream_url = chosen_format.get("url")
        if not stream_url:
            # Try to get from manifest_url for HLS/DASH
            stream_url = chosen_format.get("manifest_url")
        
        if not stream_url:
            response_template.update(
                {
                    "notify": "Не удалось получить URL потока для выбранного качества.",
                    "cmd": "back();",
                }
            )
            return jsonify(response_template)

        # Build title for the stream
        height = chosen_format.get("height") or 0
        width = chosen_format.get("width") or 0
        tbr = chosen_format.get("tbr")

        if height > 0:
            title = f"{height}p"
            if width > 0:
                title = f"{width}x{height}"
        else:
            title = "Audio"

        if tbr:
            title += f" ({round(tbr)} kbps)"

        title += f" - {chosen_format.get('format_id', 'stream')}"

        response_template["channels"].append(
            create_channel_item(
                title=title,
                icon=url_for("resources", res="film.png", _external=True),
                stream_url=maybe_proxy_stream_url(stream_url),
            )
        )
        return jsonify(response_template)

    except Exception as e:
        response_template.update(
            {"notify": f"Ошибка получения видео: {e}", "cmd": "back();"}
        )
        return jsonify(response_template)


def initialize_app():
    """Initialize application on startup"""
    print("Initializing application...")
    load_app_state()

    print("Application initialized")


def shutdown_handler(signum=None, frame=None):
    """Handle server shutdown gracefully"""
    print("Shutting down, saving app state...")
    save_app_state()
    sys.exit()


initialize_app()
atexit.register(shutdown_handler)
signal.signal(signal.SIGINT, shutdown_handler)
signal.signal(signal.SIGTERM, shutdown_handler)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)
