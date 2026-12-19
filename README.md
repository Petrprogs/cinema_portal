# Cinema Portal (Forkplayer FXML backend)

Flask-бэкенд для Forkplayer: поиск через Kinopoisk API, потоки от HdRezka / Rutracker / Rutube (Filmach) / VK Video, локальные видео, избранное и история просмотров.

---

## Провайдеры

- **HdRezka** (`videobalancers/HdRezkaApi.py`) — поиск, сезоны/эпизоды/переводы, потоки и субтитры.
- **Rutracker** (`videobalancers/RutrackerApi.py`) — поиск раздач, инфо о топике, скачивание `.torrent` (нужны логин/пароль, опционально прокси).
- **Rutube / Filmach** (`videobalancers/FilmachRutube.py`, флаг `ENABLE_RUTUBE`) — потоки через Rutube API.
- **Filmach.tv** (`videobalancers/FilmachTvApi.py`, флаг `ENABLE_FILMACH_TV`) — карточка по Kinopoisk ID (`/film/<id>` или `/serial/<id>`), HLS-потоки через встроенный плеер Collaps, фоллбек через Alloha (`videobalancers/AllohaBrowser.py`, headless Camoufox) с отдельным выбором озвучки и качества, сезоны/серии.
- **VK Video** (`videobalancers/VkVideoApi.py`, флаг `ENABLE_VKVIDEO`) — потоки через VK Video API.
- **Локальные видео** — сканирование каталогов из `LOCAL_VIDEO_DIRS`, раздача через `/serve_local_video`, magnet через `yt-dlp`.

Выбор провайдеров: `VideoBalancersApi.get_providers()` — HdRezka по факту поиска, остальные по флагам/кредам в `config.py`.

---

## Русская озвучка локальных видео (Silero/MMS)

Если рядом с локальным видео лежит субтитр (`<имя>.srt` / `<имя>.ru.srt`), в его меню на ForkPlayer появляется пункт **«Озвучить субтитры (silero)»**. Портал запускает воркер `tts_dub.py` отдельным процессом (**TTS_PYTHON** — интерпретатор с torch, в venv портала его может не быть): синтез русской дорожки по таймингам SRT (Silero v5_ru или MMS-TTS-rus, atempo-подгонка под окна реплик) + mux в копию видео (`ffmpeg -c copy`). Когда готово, в списке локальных видео появляется строка «<файл> — с озвучкой (silero)». Флаги в `config.py`: `ENABLE_TTS_DUB`, `TTS_PYTHON`, `TTS_BACKEND` (`silero`|`mms`), `TTS_VOICE` (silero: `aidar/baya/kseniya/eugene/xenia`), `DUB_WORK_DIR` (по умолчанию `dub_output/`, в git не коммитится).

Ударения Silero правит файл `stress_overrides.txt` (формат `слово=разметка`, `+` перед ударной гласной; акцентёр такие слова не переразмечает). MMS ударения текстом не правит в принципе — его токенизатор выбрасывает `+`.

Ограничения MVP: только локальные видео с соседним `.srt`; один голос на весь фильм; озвучка стримов (Rezka и пр.) не делается — для неё нужен mux в поток/HLS-rendition, это следующий шаг.

---

## Версия без мата для локальных видео (Whisper-цензор)

В меню локального видео пункт **«Версия без мата»**: воркер `censor.py` отдельным процессом (**CENSOR_PYTHON**, иначе **TTS_PYTHON**) достаёт русскую аудиодорожку, транскрибирует её Whisper'ом с таймингами по словам (faster-whisper, иначе transformers) и глушит только слова из словаря мата (`profanity.txt` поверх встроенных корней в `censor.py`) — остальное аудио не трогается, видео копируется без перекодировки (`ffmpeg -c:v copy`, аудио — AAC с мьютами). Когда готово, в списке появляется строка «<файл> — без мата». Субтитры не нужны: в них мат часто уже запикан, а дорожка — источник правды (SRT используется лишь как fallback, если Whisper недоступен). Флаги в `config.py`: `ENABLE_CENSOR`, `CENSOR_MODEL` (`small` по умолчанию, `large-v3-turbo` точнее распознаёт русский мат), `CENSOR_BACKEND`, `CENSOR_LANGUAGE`, `CENSOR_PAD_SEC`, `CENSOR_WORK_DIR` (по умолчанию `censor_output/`, в git не коммитится; рядом `words.json`/`hits.json` — вся транскрипция и найденный мат на проверку). Первый запуск долго качает модель Whisper.

Ограничения MVP: только локальные файлы (стримы Rezka и пр. не цензурятся — для них нужен транскод-прокси); выбрается одна аудиодорожка (предпочтительно русская); точность зависит от модели Whisper — тихий мат под музыку small-модель может пропустить.

---

## API Endpoints

- `/` — главная FXML-страница.
- `/search` — поиск фильмов/сериалов (Kinopoisk API).
- `/process_item` — выбор провайдера для найденного тайтла.
- `/rezka/process_item/` — навигация HdRezka (сезон/эпизод/перевод).
- `/tracker/process_item` — навигация Rutracker.
- `/filmach/process_item` — навигация Rutube/Filmach.
- `/filmachtv/process_item` — навигация Filmach.tv (сезоны/серии, HLS).
- `/filmachtv/stream` — HLS-плейлист Filmach.tv с фильтром по качеству.
- `/vkvideo/process_item` — навигация VK Video.
- `/bookmarks/` — избранное.
- `/add_to_fav/`, `/rem_from_fav/` — добавить/убрать избранное.
- `/mark_watched/` — отметить просмотренное.
- `/local_videos/` — список локальных файлов.
- `/serve_local_video` — раздача локального файла.
- `/dub_local` — старт/проверка озвучки локального видео по соседнему `.srt` (notify в FXML).
- `/dub_status` — JSON-статус джоба озвучки (`synth`/`mux`/`done`/`error`, прогресс по репликам).
- `/serve_dubbed_video`, `/serve_dub_audio` — раздача готового видео с озвучкой / аудиодорожки.
- `/censor_local` — старт/проверка версии без мата локального видео (Whisper по аудиодорожке).
- `/censor_status` — JSON-статус джоба цензора (`transcribe`/`mux`/`done`/`error`, счётчики слов/мьютов).
- `/serve_censored_video` — раздача видео без мата.
- `/stream_proxy` — проксирование HTTP-потоков (если `ENABLE_HTTP_PROXY_STREAMS=True`).
- `/image_proxy` — конвертация WebP-обложек в JPEG на лету.
- `/res/<res>` — статика (иконки из `res/`).

Авторизация: query-параметры `box_mac` (или запрос с `127.0.0.1`).

---

## Структура

- `server.py` — Flask-приложение, все эндпоинты, состояние, кэш.
- `VideoBalancersApi.py` — поиск Kinopoisk + выбор провайдеров.
- `videobalancers/` — парсеры провайдеров (`HdRezkaApi.py`, `RutrackerApi.py`, `FilmachRutube.py`, `VkVideoApi.py`).
- `tts_dub.py` — воркер русской озвучки (Silero/MMS): SRT → таймлайн → m4a → mux; запускается процессом на `TTS_PYTHON`, статус в `dub_output/<job>/job.json`.
- `censor.py` — воркер «без мата»: аудиодорожка → Whisper (word-timestamps) → мьюты матных слов → `*_clean.*`; запускается на `CENSOR_PYTHON`/`TTS_PYTHON`, статус в `censor_output/<job>/job.json`.
- `profanity.txt` — дополнительные слова цензора (regex токена на строку).
- `stress_overrides.txt` — словарь правок ударений для Silero (`слово=слово+ударение`).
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

### Rutracker, Cloudflare и прокси

Rutracker сидит за Cloudflare Managed Challenge: обычные `requests` (и даже TLS-маскировка через `curl_cffi`) режутся на логине и поиске. Поэтому портал ходит на трекер через встроенный Camoufox-браузер (headless, `videobalancers/RutrackerBrowser.py`): челлендж проходится автоматически, дальше — один долгоживущий контекст на процесс.

- Первый запрос к Rutracker после старта долгий (~30–60 с: запуск браузера + логин), дальше быстро (сессия переиспользуется).
- `RUTRACKER_URL` (дефолт `https://rutracker.net/`), зеркало меняется в `config.py`.
- Куки сессии кэшируются в `rt_cookies.txt` (формат `name:value`) — можно подсунуть вручную из живого браузера, тогда стартовый логин пропустится.
- Важно: Rutracker может быть доступен только через прокси (IPv6-only выдача / блокировки). В compose уже есть `extra_hosts` для `host.docker.internal`, в `config.py`: `RUTRACKER_PROXY = "http://host.docker.internal:10808"`. Гео отпечатка браузера подстраивается под выходной IP прокси (`geoip`), иначе CF не пропускает.
- Если трекер всё равно отваливается — эндпоинт вернёт `{"notify": ...}` вместо 500.
