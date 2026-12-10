import time

import requests

try:
    import config
except ImportError:
    print("config.py not found! Exiting...")
    exit()
from videobalancers import HdRezkaApi

class VideoBalancersApi():
    def __init__(self, kp_id=None):
        self.kp_id = kp_id
        if kp_id:
            self.url = None

    def search(self, query) -> dict:
        query = (query or "").strip()
        if not query:
            return {"films": []}
        data = {"keyword": query}
        headers = {"X-API-KEY": config.KINOPOISK_API_KEY}
        last_error = None
        for attempt in range(2):
            try:
                response = requests.get(
                    "https://kinopoiskapiunofficial.tech/api/v2.1/films/search-by-keyword",
                    params=data,
                    headers=headers,
                    timeout=20,
                )
                if response.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(1)
                    continue
                if response.status_code != 200:
                    print(
                        f"Kinopoisk search HTTP {response.status_code}: "
                        f"{response.text[:200]}"
                    )
                    return {"films": [], "error": f"HTTP {response.status_code}"}
                payload = response.json()
                if not isinstance(payload, dict):
                    return {"films": [], "error": "unexpected response"}
                payload.setdefault("films", [])
                return payload
            except requests.RequestException as e:
                last_error = e
                if attempt == 0:
                    time.sleep(1)
                    continue
            except ValueError as e:
                print(f"Kinopoisk search invalid JSON: {e}")
                return {"films": [], "error": "invalid JSON"}

        print(f"Kinopoisk search failed: {last_error}")
        return {"films": [], "error": str(last_error)}

    def get_by_id(self, kp_id) -> dict:
        """Карточка фильма по Kinopoisk ID (fallback, когда нет кэша из /search)."""
        headers = {"X-API-KEY": config.KINOPOISK_API_KEY}
        response = requests.get(
            f"https://kinopoiskapiunofficial.tech/api/v2.2/films/{kp_id}",
            headers=headers, timeout=20)
        return response.json() if response.status_code == 200 else {}

    def get_providers(self, search_data):
        rezka = HdRezkaApi.HdRezkaApi("", search_data, config.REZKA_EMAIL, config.REZKA_PASSWORD)
        if rezka.found_item:
            print("Found hdrezka")
            self.url = rezka.url

        result = []
        if getattr(config, "ENABLE_FILMACH_TV", False):
            result.append("filmachtv")
        if config.ENABLE_VKVIDEO:
            result.append("vkvideo")
        if config.ENABLE_RUTUBE:
            result.append("filmach")
        if config.RUTRACKER_USERNAME and config.RUTRACKER_PASSWORD:
            result.append("rutracker")
        if rezka.found_item:
            result.append("hdRezka")
        return result

    def get_provider(self, name, search_data=None):
        if search_data:
            return HdRezkaApi.HdRezkaApi('', search_data, config.REZKA_EMAIL, config.REZKA_PASSWORD)
        return None
