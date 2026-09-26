# Cinema Portal (Forkplayer FXML backend)

Flask-бэкенд для Forkplayer: поиск через Kinopoisk API, потоки от HdRezka / Rutracker / Rutube (Filmach) / VK Video, локальные видео, избранное и история просмотров.

---

## Провайдеры

- **HdRezka** (`videobalancers/HdRezkaApi.py`) — поиск, сезоны/эпизоды/переводы, потоки и субтитры.
- **Rutracker** (`videobalancers/RutrackerApi.py`) — поиск раздач, инфо о топике, скачивание `.torrent` (нужны логин/пароль, опционально прокси).
- **Rutube / Filmach** (`videobalancers/FilmachRutube.py`, флаг `ENABLE_RUTUBE`) — потоки через Rutube API.
- **VK Video** (`videobalancers/VkVideoApi.py`, флаг `ENABLE_VKVIDEO`) — потоки через VK Video API.
- **Локальные видео** — сканирование каталогов из `LOCAL_VIDEO_DIRS`, раздача через `/serve_local_video`, magnet через `yt-dlp`.

Выбор провайдеров: `VideoBalancersApi.get_providers()` — HdRezka по факту поиска, остальные по флагам/кредам в `config.py`.

---

## API Endpoints

- `/` — главная FXML-страница.
- `/search` — поиск фильмов/сериалов (Kinopoisk API).
- `/process_item` — выбор провайдера для найденного тайтла.
- `/rezka/process_item/` — навигация HdRezka (сезон/эпизод/перевод).
- `/tracker/process_item` — навигация Rutracker.
- `/filmach/process_item` — навигация Rutube/Filmach.
- `/vkvideo/process_item` — навигация VK Video.
- `/bookmarks/` — избранное.
- `/add_to_fav/`, `/rem_from_fav/` — добавить/убрать избранное.
- `/mark_watched/` — отметить просмотренное.
- `/local_videos/` — список локальных файлов.
- `/serve_local_video` — раздача локального файла.
- `/stream_proxy` — проксирование HTTP-потоков (если `ENABLE_HTTP_PROXY_STREAMS=True`).
- `/res/<res>` — статика (иконки из `res/`).

Авторизация: query-параметры `box_mac` (или запрос с `127.0.0.1`).

---

## Структура

- `server.py` — Flask-приложение, все эндпоинты, состояние, кэш.
- `VideoBalancersApi.py` — поиск Kinopoisk + выбор провайдеров.
- `videobalancers/` — парсеры провайдеров (`HdRezkaApi.py`, `RutrackerApi.py`, `FilmachRutube.py`, `VkVideoApi.py`).
- `utils.py` — `load_json/save_json`, `auth_required`, чистка URL, скан локальных видео.
- `templates/` — FXML-шаблоны (`main_page.json`, `search_result_page.json`).
- `res/` — иконки.
- `config.py` (не в git, см. `config.py.example`) — креды и флаги.
- `db.json` (не в git, см. `db.json.example`) — `{"bookmarks": [], "watched": []}`.
- `app_state.json` (не в git, автогенерация) — кэш соответствия `kp_id -> title`.
- `hls_output/` (не в git) — временные файлы.

---

## Setup

- Python 3.8+, `ffmpeg` в PATH (для локальных/прокси-потоков).
- `pip install -r requirements.txt`
- `cp config.py.example config.py` — заполнить `REZKA_EMAIL/PASSWORD`, `KINOPOISK_API_KEY`, `RUTRACKER_*`, флаги `ENABLE_*`.
- `cp db.json.example db.json` (или создастся при первом использовании).
- `python server.py`

Зависимости (`requirements.txt`): Flask, Flask-CORS, Flask-Caching, requests, beautifulsoup4, lxml, curl_cffi, yt-dlp.

---

## Docker (быстрое развёртывание)

Требуется Python >=3.12 в образе (в `server.py` есть вложенные кавычки в f-строках, PEP 701) — в `Dockerfile` уже `python:3.12-slim` + ffmpeg + htorrent CLI.

Compose поднимает **два сервиса**: `cinema_portal` (порт `5001`) и `htorrent` (gateway для Rutracker-стриминга, порт `1337` только внутри сети compose). Закачки htorrent лежат в общем volume `torrent-data`, который виден порталу как `/videos` — скачанное автоматически появляется в «Локальных видео».

```bash
# На сервере: исходники рядом, как в разработке
git clone http://192.168.1.245:3000/homelab/cinema_portal.git
git clone http://192.168.1.245:3000/homelab/htorrent.git
cd cinema_portal
cp config.py.example config.py   # заполнить креды/ключи
cp db.json.example db.json
touch rt_cookies.txt app_state.json
mkdir -p hls_output
# В config.py:
#   LOCAL_VIDEO_DIRS = ["/videos"]
#   HTORRENT_RADDR = "http://htorrent:1337/"
#   HTORRENT_PASSWORD = "<придумать>"   # обязан совпадать с паролем ниже
export HTORRENT_API_PASSWORD="<тот же пароль>"
docker compose up --build -d
curl "http://127.0.0.1:5001/?box_mac=test"
```

- Конфиг/данные (`config.py`, `db.json`, `app_state.json`, `hls_output/`) подмонтированы из корня проекта — персистентны, в git не коммитятся.
- Потоки Rutracker идут клиенту через `/stream_proxy` портала: внутренний адрес gateway и basic-auth наружу не торчат.
- Остановка: `docker compose down`. Обновление: `git pull && docker compose up --build -d`.

### Rutracker и Cloudflare

Программный логин (`requests`) упирается в Cloudflare Managed Challenge — обойти его нельзя ни сменой зеркала, ни TLS-маскировкой (`curl_cffi` проверен, тоже режется). Поэтому сессия берётся из живого браузера:

1. Залогиниться на Rutracker в обычном браузере (пройти challenge/капчу при необходимости).
2. В DevTools (Application → Cookies) скопировать значения `cf_clearance` и всех `bb_*` кук.
3. На сервере записать их в `rt_cookies.txt` построчно `name:value`:
   ```
   cf_clearance:xxxxx
   bb_session:xxxxx
   ```
4. `docker compose restart cinema_portal`.

При старте портал проверяет куки (`_test_connection`) и ходит с ними без логина. Куки периодически протухают — при ошибках Rutracker повторить процедуру. Запасной вариант на будущее — FlareSolverr-контейнер, пока не implemented.
