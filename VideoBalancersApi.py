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

    def search(self, query) -> list:
        data = {"keyword": query}
        headers = {"X-API-KEY": config.KINOPOISK_API_KEY}
        response = requests.get(
            f"https://kinopoiskapiunofficial.tech/api/v2.1/films/search-by-keyword", params=data, headers=headers)
        return response.json() if response.status_code == 200 else []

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
