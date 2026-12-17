import requests
import re
from datetime import date, datetime
from typing import Any, Dict, List
import threading
import time as _time
from urllib.parse import quote
from email.utils import parsedate_to_datetime
from datetime import timezone


# =========================================================
# RACE INTELLIGENCE
# TJK VERİ KAYNAĞI
# =========================================================

TJK_JSON_BASE = "https://ebayi.tjk.org/s/d/"
TJK_BASE = "https://www.tjk.org"

# TJK'ya tek oturum ve seri istek: 429 halinde tüm istekler ortak beklemeye alınır.
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive",
})
_HTTP_LOCK = threading.RLock()
_LAST_HTTP_AT = 0.0
_MIN_REQUEST_GAP = 1.5
_COOLDOWN_UNTIL = 0.0
_429_STREAK = 0
_DISCOVERY_CACHE: Dict[str, Any] = {}
_PROGRAM_CACHE: Dict[Any, Any] = {}
_CACHE_LOCK = threading.RLock()
_DISCOVERY_TTL = 300
_PROGRAM_TTL = 180


def _cooldown_remaining() -> int:
    return max(0, int(_COOLDOWN_UNTIL - _time.time()))


def _start_cooldown(response=None, default=900):
    global _COOLDOWN_UNTIL, _429_STREAK
    wait = default
    if response is not None:
        raw = str(response.headers.get("Retry-After", "")).strip()
        if raw.isdigit():
            wait = int(raw)
        elif raw:
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                wait = max(60, int((dt - datetime.now(timezone.utc)).total_seconds()))
            except Exception:
                pass
    _429_STREAK = min(_429_STREAK + 1, 5)
    wait = max(wait, min(900 * (2 ** (_429_STREAK - 1)), 3600))
    _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, _time.time() + min(wait, 3600))


def _tjk_get(url: str, *, timeout=30, headers=None, **kwargs):
    """Doğrudan TJK HTTP çağrısı; istekleri seri yürütür ve 429'da durur."""
    global _LAST_HTTP_AT
    with _HTTP_LOCK:
        remaining = _cooldown_remaining()
        if remaining:
            raise RuntimeError(f"TJK erişim beklemesinde; yaklaşık {remaining // 60 + 1} dakika sonra tekrar deneyin.")
        gap = _MIN_REQUEST_GAP - (_time.monotonic() - _LAST_HTTP_AT)
        if gap > 0:
            _time.sleep(gap)
        response = _HTTP_SESSION.get(url, timeout=timeout, headers=headers, **kwargs)
        _LAST_HTTP_AT = _time.monotonic()
        if response.status_code == 429:
            _start_cooldown(response)
            raise RuntimeError(f"TJK HTTP 429: istekler durduruldu; yaklaşık {_cooldown_remaining() // 60 + 1} dakika beklenmeli.")
        if response.status_code == 403:
            _start_cooldown(response, default=300)
            raise RuntimeError("TJK HTTP 403: erişim geçici olarak sınırlandı.")
        return response


def _get_http_session() -> requests.Session:
    # Geriye dönük uyumluluk; tüm çağrılar ortak oturum kullanır.
    return _HTTP_SESSION


# =========================================================
# ŞEHİR LİSTESİ
# =========================================================

CITY_IDS = {
    "Ankara": 5,
    "Kocaeli": 9,
    "İstanbul": 3,
    "Bursa": 4,
    "İzmir": 2,
    "Adana": 1,
    "Elazığ": 7,
    "Diyarbakır": 6,
    "Şanlıurfa": 8,
    "Antalya": 10,
}


# =========================================================
# YARDIMCI FONKSİYONLAR
# =========================================================

# =========================================================
# HTTP CONNECTION POOL
# =========================================================
# Her tjk thread kendi requests.Session nesnesini kullanır.
# Böylece TCP/TLS bağlantıları mümkün olduğunca yeniden kullanılır;
# veri şeması ve analiz mantığı değişmez.
_SESSION_LOCAL = threading.local()

def _get_http_session() -> requests.Session:
    session = getattr(_SESSION_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Race-Intelligence-Streamlit/34",
            "Accept": "application/json,text/plain,*/*",
        })
        _SESSION_LOCAL.session = session
    return session


def normalize_text(value: Any) -> str:
    if value is None:
        return ""

    return " ".join(str(value).replace("\xa0", " ").split()).strip()


def normalize_date(value: Any) -> str:
    """
    Streamlit date_input:
        datetime.date
        veya YYYY-MM-DD

    TJK API:
        YYYY-MM-DD
    """

    if isinstance(value, datetime):
        return value.date().isoformat()

    if isinstance(value, date):
        return value.isoformat()

    text = normalize_text(value)

    if not text:
        return date.today().isoformat()

    # YYYY-MM-DD
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text

    # DD/MM/YYYY
    if len(text) == 10 and text[2] == "/" and text[5] == "/":
        dd = text[0:2]
        mm = text[3:5]
        yyyy = text[6:10]
        return f"{yyyy}-{mm}-{dd}"

    # DD.MM.YYYY
    if len(text) == 10 and text[2] == "." and text[5] == ".":
        dd = text[0:2]
        mm = text[3:5]
        yyyy = text[6:10]
        return f"{yyyy}-{mm}-{dd}"

    return text


def format_date_tr(value: Any) -> str:
    iso = normalize_date(value)

    try:
        y, m, d = iso.split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return iso


# =========================================================
# DOĞRUDAN TJK JSON PROGRAM BAĞLANTISI
# =========================================================

def _tjk_json_date(date_value: Any) -> str:
    return datetime.strptime(normalize_date(date_value), "%Y-%m-%d").strftime("%Y%m%d")


def _first(d: Dict[str, Any], *keys, default=""):
    for key in keys:
        value = d.get(key)
        if value not in (None, "", "-", "—", "–"):
            return value
    return default


def _json_rows(payload: Any) -> List[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "hipodromlar", "hippodromes", "venues", "program", "kosular", "RACE"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _race_records(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("kosular", "KOSULAR", "races", "RACE", "data", "program"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                return [x for x in value.values() if isinstance(x, dict)]
    return []


def _canonical_city_name(value: Any) -> str:
    s = normalize_text(value)
    s = re.sub(r"\\s+Hipodromu\\s*$", "", s, flags=re.I)
    key = (s.lower().replace("ı", "i").replace("ş", "s").replace("ğ", "g")
           .replace("ü", "u").replace("ö", "o").replace("ç", "c"))
    aliases = {
        "ankara": "Ankara", "kocaeli": "Kocaeli", "istanbul": "İstanbul",
        "bursa": "Bursa", "izmir": "İzmir", "adana": "Adana",
        "elazig": "Elazığ", "diyarbakir": "Diyarbakır",
        "sanliurfa": "Şanlıurfa", "antalya": "Antalya",
    }
    return aliases.get(key, s)


def _discover_tjk_venues(date_value: Any, timeout: int = 25) -> List[str]:
    iso = normalize_date(date_value)
    with _CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get(iso)
        if cached and _time.time() - cached[0] < _DISCOVERY_TTL:
            return list(cached[1])

    url = f"{TJK_JSON_BASE}program/{_tjk_json_date(iso)}/yarislar.json"
    response = _tjk_get(url, timeout=timeout, headers={
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://ebayi.tjk.org/",
    })
    response.raise_for_status()
    payload = response.json()

    venues: List[str] = []
    venue_keys: Dict[str, str] = {}
    for item in _json_rows(payload):
        if not isinstance(item, dict):
            continue
        raw_city = _first(item, "YER", "yer", "AD", "ad", "KEY", "key")
        city = _canonical_city_name(raw_city)
        key = normalize_text(_first(item, "KEY", "key"))
        if city in CITY_IDS and key:
            if city not in venues:
                venues.append(city)
            venue_keys[city] = key

    if not venues:
        raise RuntimeError(f"TJK {iso} tarihli yarislar.json içinde hipodrom kaydı bulunamadı.")

    with _CACHE_LOCK:
        _DISCOVERY_CACHE[iso] = (_time.time(), venues)
        # Anahtarları tarih+şehir bazında sakla; tarih değişince eski KEY kullanılmaz.
        for city, key in venue_keys.items():
            _DISCOVERY_CACHE[(iso, city)] = (_time.time(), key)
    return venues


def _map_tjk_json_horse(horse: Dict[str, Any]) -> Dict[str, Any]:
    h = dict(horse)
    # KOD atın TJK kimliğidir; KEY koşucu/katılımcı anahtarı olabilir.
    h["atId"] = str(_first(h, "KOD", "ATID", "AtId", "atId", "horseId", "id", default=""))
    h["name"] = _first(h, "AD", "ATADI", "AtAdi", "name", "horseName")
    h["no"] = _first(h, "NO", "S", "NUMARA", "number", "no")
    h["age"] = _first(h, "YAS", "YAŞ", "age", "yas")
    h["weight"] = _first(h, "KILO", "SIKLET", "SİKLET", "weight")
    h["jockey"] = _first(h, "JOKEYADI", "JOKEY", "Jokey", "jockey")
    h["trainer"] = _first(h, "ANTRENORADI", "ANT", "ANTRENOR", "trainer")
    h["owner"] = _first(h, "SAHIPADI", "SAHIP", "owner")
    h["hp"] = _first(h, "HP", "HANDIKAP", "hp")
    h["last6"] = _first(h, "SON6", "SON6Y", "SON_ALTI", "last6")
    h["form"] = _first(h, "FORMA", "FORM", "form", default=h["last6"])
    h["agf"] = _first(h, "AGF1", "AGF", "agf")
    h["odds"] = _first(h, "GANYAN", "GNY", "ODDS", "odds")
    h["st"] = _first(h, "START", "ST", "KULVAR", "st")
    h["kgs"] = _first(h, "KGS", "kgs")
    return h


def _map_tjk_json_race(race: Dict[str, Any], index: int):
    raw_horses = _first(race, "atlar", "ATLAR", "horses", "AT", default=[])
    if isinstance(raw_horses, dict):
        raw_horses = list(raw_horses.values())
    horses = [_map_tjk_json_horse(h) for h in raw_horses if isinstance(h, dict)] if isinstance(raw_horses, list) else []
    if not horses:
        return None
    no = _first(race, "NO", "KOSUNO", "KOSU_NO", "no", default=index)
    distance = _first(race, "MESAFE", "DISTANCE", "distance")
    surface = _first(race, "PISTADI_TR", "PIST", "PİST", "SURFACE", "surface")
    race_name = _first(race, "KOSUADI", "AD", "KOSU_ADI", "name", default=f"Koşu {no}")
    return {
        **race,
        "no": no,
        "time": _first(race, "SAAT", "TIME", "time"),
        "name": race_name,
        "distance": distance,
        "surface": surface,
        "meta": {
            "distance": distance, "surface": surface, "raceName": race_name,
            "raceType": _first(race, "CINSDETAY_TR", "GRUP_TR", "KOSUTIPI", "raceType"),
            "detail": _first(race, "BILGI_TR", "BILGI", "ACIKLAMA"),
        },
        "horses": horses,
    }


def fetch_tjk(date_value: Any, city: str, timeout: int = 45) -> Dict[str, Any]:
    iso = normalize_date(date_value)
    city = _canonical_city_name(city)
    if city not in CITY_IDS:
        raise ValueError(f"Bilinmeyen hipodrom: {city}")

    cache_key = (iso, city)
    with _CACHE_LOCK:
        cached = _PROGRAM_CACHE.get(cache_key)
        if cached and _time.time() - cached[0] < _PROGRAM_TTL:
            return dict(cached[1])

    # Bu tarihin hipodrom KEY bilgisini mutlaka aynı tarihli index'ten al.
    with _CACHE_LOCK:
        venue_entry = _DISCOVERY_CACHE.get((iso, city))
    if not venue_entry:
        _discover_tjk_venues(iso, timeout=min(timeout, 25))
        with _CACHE_LOCK:
            venue_entry = _DISCOVERY_CACHE.get((iso, city))
    venue_key = venue_entry[1] if venue_entry else None
    if not venue_key:
        raise RuntimeError(f"{iso} tarihinde {city} hipodromu TJK program listesinde bulunamadı.")

    url = f"{TJK_JSON_BASE}program/{_tjk_json_date(iso)}/full/{venue_key}.json"
    response = _tjk_get(url, timeout=timeout, headers={
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://ebayi.tjk.org/",
    })
    response.raise_for_status()
    payload = response.json()
    races = []
    for index, raw in enumerate(_race_records(payload), 1):
        mapped = _map_tjk_json_race(raw, index)
        if mapped:
            races.append(mapped)
    races.sort(key=lambda r: int(r["no"]) if str(r.get("no", "")).isdigit() else 999)
    if not races:
        raise RuntimeError(f"TJK {city} için {iso} tarihli JSON içinde koşu/at kaydı bulunamadı.")

    result = {
        "ok": True, "source": "TJK ebayi JSON (doğrudan)", "date": iso,
        "city": city, "status": response.status_code, "sourceUrl": response.url,
        "raceCount": len(races), "horseCount": sum(len(r["horses"]) for r in races),
        "races": races,
    }
    with _CACHE_LOCK:
        _PROGRAM_CACHE[cache_key] = (_time.time(), result)
    return result


def fetch_worker(date_value: Any, city: str, timeout: int = 45) -> Dict[str, Any]:
    """Eski app.py çağrılarıyla uyumluluk; bağlantı doğrudan TJK'ya yapılır."""
    return fetch_tjk(date_value, city, timeout)


def get_program(date_value: Any, city: str) -> Dict[str, Any]:
    iso_date = normalize_date(date_value)
    city = _canonical_city_name(city)
    data = fetch_tjk(iso_date, city)
    races = data.get("races", [])
    total_horses = sum(len(r.get("horses", [])) for r in races if isinstance(r, dict))
    result = {
        "ok": True, "source": data.get("source", "TJK Günlük Yarış Programı"),
        "date": iso_date, "date_tr": format_date_tr(iso_date), "city": city,
        "races": races, "race_count": len(races), "raceCount": len(races),
        "total_horses": total_horses, "horse_count": total_horses,
        "horseCount": total_horses, "status": data.get("status"),
        "source_url": data.get("sourceUrl", ""),
        "debug": {
            "transport": "Doğrudan TJK JSON",
            "date": iso_date, "city": city, "city_id": CITY_IDS.get(city),
            "race_count": len(races), "total_horse_count": total_horses,
            "source_url": data.get("sourceUrl", ""),
        },
    }
    return normalize_program(result)


def normalize_horse(horse: Dict[str, Any]) -> Dict[str, Any]:
    """
    TJK JSON -> Streamlit ortak at şeması.

    TJK'nın döndürdüğü alanlar korunur; ayrıca app.py'nin
    kullandığı V34 alan adları da oluşturulur.
    """
    if not isinstance(horse, dict):
        return {}

    result = dict(horse)

    # Ortak / TJK alanları
    result["name"] = (
        result.get("name")
        or result.get("horse")
        or result.get("horseName")
        or result.get("At İsmi")
        or ""
    )

    result["no"] = (
        result.get("no")
        or result.get("number")
        or result.get("numara")
        or result.get("s")
        or result.get("S")
        or ""
    )

    result["age"] = (
        result.get("age")
        or result.get("yas")
        or result.get("Yaş")
        or ""
    )

    result["weight"] = (
        result.get("weight")
        or result.get("siklet")
        or result.get("Sıklet")
        or result.get("kilo")
        or ""
    )

    result["jockey"] = (
        result.get("jockey")
        or result.get("jokey")
        or result.get("Jokey")
        or result.get("jockeyName")
        or ""
    )

    result["hp"] = (
        result.get("hp")
        or result.get("HP")
        or result.get("rating")
        or result.get("RT")
        or ""
    )

    result["last6"] = (
        result.get("last6")
        or result.get("son6")
        or result.get("Son 6 Y.")
        or result.get("lastSix")
        or ""
    )

    result["agf"] = (
        result.get("agf")
        or result.get("AGF")
        or ""
    )

    # AGF ile ganyan/odds birbirine karıştırılmaz.
    result["odds"] = (
        result.get("odds")
        or result.get("Gny")
        or ""
    )

    result["st"] = (
        result.get("st")
        or result.get("St")
        or result.get("start")
        or ""
    )

    result["kgs"] = (
        result.get("kgs")
        or result.get("KGS")
        or ""
    )

    result["form"] = (
        result.get("form")
        or result.get("Forma")
        or result.get("last6")
        or ""
    )

    result["trainer"] = (
        result.get("trainer")
        or result.get("antrenor")
        or result.get("Antrenörü")
        or result.get("trainerName")
        or ""
    )

    result["owner"] = (
        result.get("owner")
        or result.get("sahip")
        or result.get("Sahip")
        or result.get("ownerName")
        or ""
    )

    # Gerçek TJK at kimliğini standartlaştır.
    # ÖNEMLİ: program numarası (no) hiçbir zaman atId yerine kullanılmaz.
    at_id = (
        result.get("atId")
        or result.get("at_id")
        or result.get("horseId")
        or result.get("horse_id")
        or result.get("horseKey")
        or result.get("horse_key")
        or result.get("id")
        or result.get("Id")
        or ""
    )
    if at_id not in (None, ""):
        result["atId"] = str(at_id)
        result["at_id"] = str(at_id)

    # app.py'nin kullandığı V34 alan adları
    result["at_ismi"] = result["name"]
    result["numara"] = result["no"]
    result["yas"] = result["age"]
    result["siklet"] = result["weight"]
    result["jokey"] = result["jockey"]

    return result


def normalize_program(program: Dict[str, Any]) -> Dict[str, Any]:
    """
    TJK yarış şemasını app.py'nin beklediği ortak şemaya çevirir.
    TJK verisinin orijinal alanları korunur.
    """
    if not isinstance(program, dict):
        return {
            "ok": False,
            "races": [],
            "race_count": 0,
            "total_horses": 0,
        }

    races = program.get("races", [])
    if not isinstance(races, list):
        races = []

    normalized_races = []

    for index, race in enumerate(races, start=1):
        if not isinstance(race, dict):
            continue

        item = dict(race)

        meta = item.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        item["meta"] = meta

        race_no = (
            item.get("race_number")
            or item.get("no")
            or item.get("number")
            or index
        )

        race_time = (
            item.get("race_time")
            or item.get("time")
            or meta.get("time")
            or ""
        )

        distance = (
            item.get("distance")
            or meta.get("distance")
            or ""
        )

        surface = (
            item.get("surface")
            or meta.get("surface")
            or ""
        )

        condition = (
            item.get("condition")
            or meta.get("condition")
            or meta.get("detail")
            or meta.get("raceName")
            or ""
        )

        horses = item.get("horses", [])
        if not isinstance(horses, list):
            horses = []

        normalized_horses = [
            normalize_horse(h)
            for h in horses
            if isinstance(h, dict)
        ]

        # TJK alanlarını koru + app.py uyumlu alanları ekle
        item["race_number"] = race_no
        item["race_time"] = race_time
        item["distance"] = distance
        item["surface"] = surface
        item["condition"] = condition
        item["no"] = race_no
        item["time"] = race_time
        item["horses"] = normalized_horses

        normalized_races.append(item)

    program["races"] = normalized_races

    program["race_count"] = len(normalized_races)
    program["raceCount"] = len(normalized_races)

    total = sum(len(r["horses"]) for r in normalized_races)

    program["total_horses"] = total
    program["horse_count"] = total
    program["horseCount"] = total

    # Doğrudan TJK bağlantısını debug ekranında göster
    debug = program.get("debug")
    if not isinstance(debug, dict):
        debug = {}

    debug.setdefault("transport", "Doğrudan TJK JSON")
    debug["city_id"] = CITY_IDS.get(program.get("city"))
    debug["race_count"] = len(normalized_races)
    debug["total_horse_count"] = total
    debug["horses_per_race"] = {
        str(r.get("race_number", i + 1)): len(r.get("horses", []))
        for i, r in enumerate(normalized_races)
    }

    program["debug"] = debug

    return program


def get_supported_cities() -> List[str]:
    return list(CITY_IDS.keys())


def get_city_id(city: str) -> int:
    city = normalize_text(city)

    if city not in CITY_IDS:
        raise ValueError(
            f"Bilinmeyen hipodrom: {city}"
        )

    return CITY_IDS[city]



def get_active_cities(date_value: Any) -> List[str]:
    """Yalnızca seçilen tarihin TJK JSON listesinde bulunan hipodromları döndürür."""
    try:
        return _discover_tjk_venues(date_value)
    except Exception:
        return []


def tjk_health() -> Dict[str, Any]:
    """Geriye dönük isim uyumluluğu; doğrudan TJK JSON index bağlantısını sınar."""
    try:
        iso = date.today().isoformat()
        url = f"{TJK_JSON_BASE}program/{_tjk_json_date(iso)}/yarislar.json"
        response = _tjk_get(url, timeout=15, headers={"Accept": "application/json", "Referer": "https://ebayi.tjk.org/"})
        response.raise_for_status()
        return {"ok": True, "status": response.status_code, "source": url}
    except Exception as exc:
        return {"ok": False, "status": 0, "error": str(exc)}


def worker_health() -> Dict[str, Any]:
    """Eski app.py çağrıları için uyumluluk; kontrol doğrudan TJK'ya yapılır."""
    return tjk_health()


# =========================================================
# GERÇEK AT GEÇMİŞİ / GALOP VERİSİ
# =========================================================

def _clean_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(value.replace("\xa0", " ").split()).strip()
    return value


def _first_nonempty(d: Dict[str, Any], keys: List[str], default: Any = "") -> Any:
    for key in keys:
        if key in d and d.get(key) not in (None, "", "-", "—", "–"):
            return _clean_value(d.get(key))
    return default


_HISTORY_KEYS = {
    "date": ["date", "tarih", "Tarih", "Date"],
    "city": ["city", "şehir", "sehir", "hipodrom", "Hipodrom", "Hipo"],
    "distance": ["distance", "mesafe", "Msf", "msf", "Msf."],
    "surface": ["surface", "pist", "Pist", "track", "zemin", "Surface"],
    "post": ["post", "start", "St", "st", "kulvar", "Kulvar"],
    "time": ["time", "derece", "Derece", "finishTime", "süre", "Sure"],
    "weight": ["weight", "kilo", "Kilo", "siklet", "Sıklet"],
    "jockey": ["jockey", "jokey", "Jokey", "jockeyName"],
    "group": ["group", "grup", "Grup"],
    "raceName": ["raceName", "race_name", "kosu", "Koşu", "Koşu Adı", "race"],
    "raceType": ["raceType", "race_type", "kosuTuru", "Koşu Türü", "type", "tur"],
    "trainer": ["trainer", "antrenor", "Antrenör", "Antrenörü", "trainerName"],
    "owner": ["owner", "sahip", "Sahip", "ownerName"],
    "hp": ["hp", "HP", "handicap", "handikap", "RT", "rt"],
    "prize": ["prize", "ikramiye", "Ikramiye", "İkramiye", "Kazanç", "kazanc", "earnings", "earning", "prizeAmount", "prize_amount"],
    "l20": ["l20", "L20", "son20", "Son20"],
    "place": ["place", "sira", "Sıra", "S", "finish", "rank", "dereceSirasi"],
}


def _normalize_history_row(row: Any) -> Dict[str, Any] | None:
    """TJK/TJK geçmiş satırını BİZİM SKOR'un ortak şemasına çevirir."""
    if isinstance(row, dict):
        src = dict(row)
        out = dict(row)
        for target, aliases in _HISTORY_KEYS.items():
            value = _first_nonempty(src, aliases, "")
            if value not in (None, ""):
                out[target] = value
        # Bazı TJK sürümlerinde yalnızca 'finish' veya 'S' bulunur.
        if not out.get("place"):
            out["place"] = _first_nonempty(src, ["finish", "S", "sira", "siraNo", "rank"], "")
        return out

    if isinstance(row, (list, tuple)):
        # TJK AtKosuBilgileri tablosunun bilinen kolon sırası.
        cols = [
            "date", "city", "distance", "surface", "post", "time",
            "weight", "jockey", "group", "raceName", "raceType",
            "trainer", "owner", "hp", "prize", "l20",
        ]
        vals = list(row)
        if len(vals) < 3:
            return None
        out = {cols[i]: _clean_value(vals[i]) for i in range(min(len(vals), len(cols)))}
        # Bazı tablolar sıralamayı ayrıca taşıyabilir.
        if len(vals) > 16:
            out["place"] = _clean_value(vals[16])
        return out
    return None


def _extract_history_payload(data: Any) -> List[Dict[str, Any]]:
    """JSON cevabındaki history/rows/items/results/data katmanlarını esnekçe bulur."""
    candidates: List[Any] = []

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 5:
            return
        if isinstance(obj, dict):
            for key in ("history", "History", "rows", "Rows", "items", "Items",
                        "results", "Results", "data", "Data"):
                value = obj.get(key)
                if isinstance(value, list):
                    candidates.append(value)
                elif isinstance(value, dict):
                    walk(value, depth + 1)
            # history doğrudan tek nesne olarak gelirse
            if any(k in obj for k in ("date", "tarih", "Tarih", "distance", "mesafe", "Derece", "derece")):
                candidates.append([obj])
        elif isinstance(obj, list):
            candidates.append(obj)
            for item in obj[:5]:
                if isinstance(item, (dict, list)):
                    walk(item, depth + 1)

    walk(data)

    best: List[Dict[str, Any]] = []
    for cand in candidates:
        rows = []
        for raw in cand:
            nr = _normalize_history_row(raw)
            if nr:
                rows.append(nr)
        if len(rows) > len(best):
            best = rows
    return best


def _money_to_float(value: Any) -> float:
    if value in (None, "", "-", "—", "–"):
        return 0.0
    s = str(value).strip().replace("₺", "").replace("TL", "").replace("tl", "").strip()
    # 1.234.567,89 -> 1234567.89
    if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    try:
        return float(m.group(0)) if m else 0.0
    except Exception:
        return 0.0


def _earnings_from_history(history: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = 0.0
    year = 0.0
    current_year = date.today().year
    for row in history:
        prize = _first_nonempty(row, _HISTORY_KEYS["prize"], "")
        amount = _money_to_float(prize)
        total += amount
        ds = str(_first_nonempty(row, _HISTORY_KEYS["date"], ""))
        if str(current_year) in ds:
            year += amount
    return {"total": total if total > 0 else None, "year": year if year > 0 else None}


def _merge_history(primary: List[Dict[str, Any]], fallback: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aynı yarışları tarih+şehir+mesafe+derece ile tekilleştirerek birleştirir."""
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in (primary or []) + (fallback or []):
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("date") or row.get("tarih") or ""),
            str(row.get("city") or row.get("şehir") or ""),
            str(row.get("distance") or row.get("mesafe") or ""),
            str(row.get("time") or row.get("derece") or ""),
            str(row.get("place") or row.get("S") or row.get("sira") or ""),
        )
        if key == ("", "", "", "", ""):
            key = ("raw", repr(sorted(row.items()))[:500])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out



class _TJKTableParser:
    """TJK HTML tablosunu stdlib ile parse eder; BeautifulSoup gerektirmez."""
    def __init__(self):
        from html.parser import HTMLParser
        self.rows = []
        self._row = None
        self._cell = None
        self._buf = []
        self._href = ""

    def feed(self, html_text: str):
        from html.parser import HTMLParser
        outer = self

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                tag = tag.lower()
                if tag == "tr":
                    outer._row = []
                elif tag in ("td", "th") and outer._row is not None:
                    outer._cell = {"text": [], "href": ""}
                    outer._buf = []
                elif tag == "a" and outer._cell is not None:
                    for k, v in attrs:
                        if k.lower() == "href":
                            outer._cell["href"] = v or ""

            def handle_data(self, data):
                if outer._cell is not None:
                    outer._cell["text"].append(data)

            def handle_endtag(self, tag):
                tag = tag.lower()
                if tag in ("td", "th") and outer._cell is not None and outer._row is not None:
                    txt = " ".join("".join(outer._cell["text"]).split())
                    outer._row.append((txt, outer._cell.get("href", "")))
                    outer._cell = None
                elif tag == "tr" and outer._row is not None:
                    if outer._row:
                        outer.rows.append(outer._row)
                    outer._row = None

        # HTMLParser.feed() None döndürür; gerçek satırlar self.rows içindedir.
        # Eski kod feed() dönüşünü rows olarak aldığı için rows=None oluyor ve
        # doğrudan TJK fallback'i hiç parse edilemiyordu.
        P(convert_charrefs=True).feed(html_text or "")
        return self.rows


def _direct_tjk_history(at_id: str, timeout: int = 25) -> List[Dict[str, Any]]:
    """TJK AtKosuBilgileri sayfasını doğrudan okuyup ortak geçmiş şemasına çevirir.

    TJK'nin gerçek AtKosuBilgileri tablosu 2026 sürümünde tipik olarak şu sıradadır:
    Tarih, Şehir, Msf, Pist, S, Derece, Sıklet, Takı, Jokey, St, Gny,
    Grup, K. No-K. Adı, Kcins, Ant., Sahip, HP, Ikramiye, S20.

    Buradaki kritik nokta: ``S`` bitiriş sırasıdır, ``St`` ise start/kulvardır.
    Eski parser bu iki alanı karıştırıyor ve 16 kolonluk eski şemaya zorladığı
    için geçmiş verisini BİZİM SKOR'a kullanılabilir biçimde aktaramıyordu.
    """
    urls = [
        f"https://www.tjk.org/TR/kurumsal/Query/ConnectedPage/AtKosuBilgileri?1=1&QueryParameter_AtId={at_id}",
        f"https://www.tjk.org/TR/map/Query/ConnectedPage/AtKosuBilgileri?1=1&QueryParameter_AtId={at_id}",
        f"https://www.tjk.org/TR/YarisSever/Query/ConnectedPage/AtKosuBilgileri?1=1&QueryParameter_AtId={at_id}",
    ]
    last_error = None

    def norm_header(x: str) -> str:
        x = _clean_value(x).lower()
        x = (x.replace("ı", "i").replace("ş", "s").replace("ğ", "g")
               .replace("ü", "u").replace("ö", "o").replace("ç", "c"))
        x = re.sub(r"[^a-z0-9]+", "", x)
        return x

    header_alias = {
        "tarih": "date", "sehir": "city", "msf": "distance", "mesafe": "distance",
        "pist": "surface", "s": "place", "derece": "time", "siklet": "weight",
        "taki": "equipment", "jokey": "jockey", "st": "post", "gny": "odds",
        "grup": "group", "knokko": "raceName", "kno-kadi": "raceName",
        "kno-kadi": "raceName", "kcins": "raceType", "ant": "trainer",
        "ant": "trainer", "sahip": "owner", "hp": "hp", "ikramiye": "prize",
        "s20": "l20",
    }

    for url in urls:
        try:
            response = _tjk_get(
                url,
                timeout=timeout,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://www.tjk.org/",
                    "Cache-Control": "no-cache",
                },
            )
            if response.status_code >= 400:
                last_error = RuntimeError(f"TJK HTTP {response.status_code}")
                continue

            parser = _TJKTableParser()
            rows = parser.feed(response.text or "")
            parsed: List[Dict[str, Any]] = []
            header_idx = None
            header_map: Dict[int, str] = {}

            # Önce gerçek başlık satırını bul.
            for ri, cells in enumerate(rows):
                texts = [_clean_value(c[0]) for c in cells]
                norms = [norm_header(x) for x in texts]
                if "tarih" in norms and ("derece" in norms or "pist" in norms) and ("ikramiye" in norms or "hp" in norms):
                    header_idx = ri
                    for ci, h in enumerate(norms):
                        if h in header_alias:
                            header_map[ci] = header_alias[h]
                    break

            for ri, cells in enumerate(rows):
                if header_idx is not None and ri <= header_idx:
                    continue
                texts = [_clean_value(c[0]) for c in cells]
                if len(texts) < 8:
                    continue
                first = str(texts[0] if texts else "")
                if not re.search(r"\d{1,2}[./]\d{1,2}[./]20\d{2}", first):
                    continue

                row: Dict[str, Any] = {}
                if header_map:
                    for ci, key in header_map.items():
                        if ci < len(texts):
                            row[key] = texts[ci]
                else:
                    # Fallback: güncel TJK tablosunun bilinen 19 kolon sırası.
                    cols = [
                        "date", "city", "distance", "surface", "place", "time", "weight",
                        "equipment", "jockey", "post", "odds", "group", "raceName", "raceType",
                        "trainer", "owner", "hp", "prize", "l20",
                    ]
                    row = {cols[i]: texts[i] for i in range(min(len(cols), len(texts)))}

                nr = _normalize_history_row(row)
                if nr and nr.get("date"):
                    parsed.append(nr)

            if parsed:
                return parsed
            last_error = RuntimeError("TJK geçmiş tablosu bulundu ancak yarış satırı ayrıştırılamadı")
        except Exception as exc:
            last_error = exc
            if _cooldown_remaining():
                break

    if last_error:
        raise last_error
    return []

def get_horse_history(at_id: Any, timeout: int = 45) -> Dict[str, Any]:
    if at_id in (None, ""):
        return {"ok": False, "history": [], "error": "atId yok"}
    try:
        history = _direct_tjk_history(str(at_id), timeout=min(timeout, 25))
        return {
            "ok": bool(history), "history": history, "historyCount": len(history),
            "earnings": _earnings_from_history(history),
            "historySource": "TJK AtKosuBilgileri (doğrudan)",
            "atId": str(at_id),
        }
    except Exception as exc:
        return {"ok": False, "history": [], "historyCount": 0, "error": str(exc)}


def get_horse_workouts(horse: str, timeout: int = 45) -> Dict[str, Any]:
    """TJK idman istatistikleri sayfasını doğrudan okuyup satırları döndürür."""
    horse_name = normalize_text(horse)
    if not horse_name:
        return {"ok": False, "workouts": [], "error": "At adı yok"}
    urls = [
        f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?1=1&QueryParameter_ATADI={quote(horse_name)}",
        f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?1=1&QueryParameter_AtAdi={quote(horse_name)}",
    ]
    last_error = None
    for url in urls:
        try:
            response = _tjk_get(url, timeout=min(timeout, 30), headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": f"{TJK_BASE}/",
            })
            response.raise_for_status()
            rows = _TJKTableParser().feed(response.text or "")
            workouts = []
            for cells in rows:
                values = [_clean_value(c[0]) for c in cells]
                if len(values) >= 2 and any(values):
                    workouts.append({"values": values, "date": values[0], "raw": values})
            if workouts:
                return {"ok": True, "workouts": workouts, "workoutCount": len(workouts),
                        "workoutSource": "TJK IdmanIstatistikleri (doğrudan)"}
            last_error = RuntimeError("TJK idman sayfası açıldı ancak galop satırı ayrıştırılamadı.")
        except Exception as exc:
            last_error = exc
            # 403/429 ortak cooldown başlattıysa alternatif URL'yi deneme.
            if _cooldown_remaining():
                break
    return {"ok": False, "workouts": [], "error": str(last_error or "TJK galop verisi bulunamadı.")}


def get_horse_enrichment(
    at_id: Any, horse: str, timeout: int = 30, target_date: Any = None,
    target_city: str = "", target_distance: Any = None, target_surface: str = "",
    target_class: str = "",
) -> Dict[str, Any]:
    """At geçmişi ve galoplarını doğrudan TJK'dan, seri ve ortak limit kontrolüyle alır."""
    # Aynı at için iki eşzamanlı TJK isteği üretme; 429 riskini azalt.
    history_data = get_horse_history(at_id, timeout=timeout)
    workout_data = get_horse_workouts(horse, timeout=timeout)
    history = history_data.get("history", []) if isinstance(history_data, dict) else []
    workouts = workout_data.get("workouts", []) if isinstance(workout_data, dict) else []
    history = history if isinstance(history, list) else []
    workouts = workouts if isinstance(workouts, list) else []
    errors = []
    if not history and history_data.get("error"):
        errors.append(f"history: {history_data['error']}")
    if not workouts and workout_data.get("error"):
        errors.append(f"workouts: {workout_data['error']}")
    result = {
        "ok": bool(history or workouts), "history": history, "workouts": workouts,
        "historyCount": len(history), "workoutCount": len(workouts),
        "earnings": history_data.get("earnings") or _earnings_from_history(history),
        "historySource": history_data.get("historySource", "TJK doğrudan"),
    }
    if at_id not in (None, ""):
        result["atId"] = str(at_id)
    if errors:
        result["error"] = " | ".join(errors)
    return result


# =========================================================
# GERİYE DÖNÜK UYUMLULUK
# =========================================================

def fetch_program(
    date_value: Any,
    city: str,
) -> Dict[str, Any]:

    return normalize_program(
        get_program(
            date_value,
            city,
        )
    )


def load_program(
    date_value: Any,
    city: str,
) -> Dict[str, Any]:

    return normalize_program(
        get_program(
            date_value,
            city,
        )
    )import requests
import re
from datetime import date, datetime
from typing import Any, Dict, List
import threading
import time as _time
from urllib.parse import quote
from email.utils import parsedate_to_datetime
from datetime import timezone


# =========================================================
# RACE INTELLIGENCE
# TJK VERİ KAYNAĞI
# =========================================================

TJK_JSON_BASE = "https://ebayi.tjk.org/s/d/"
TJK_BASE = "https://www.tjk.org"

# TJK'ya tek oturum ve seri istek: 429 halinde tüm istekler ortak beklemeye alınır.
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive",
})
_HTTP_LOCK = threading.RLock()
_LAST_HTTP_AT = 0.0
_MIN_REQUEST_GAP = 1.5
_COOLDOWN_UNTIL = 0.0
_429_STREAK = 0
_DISCOVERY_CACHE: Dict[str, Any] = {}
_PROGRAM_CACHE: Dict[Any, Any] = {}
_CACHE_LOCK = threading.RLock()
_DISCOVERY_TTL = 300
_PROGRAM_TTL = 180


def _cooldown_remaining() -> int:
    return max(0, int(_COOLDOWN_UNTIL - _time.time()))


def _start_cooldown(response=None, default=900):
    global _COOLDOWN_UNTIL, _429_STREAK
    wait = default
    if response is not None:
        raw = str(response.headers.get("Retry-After", "")).strip()
        if raw.isdigit():
            wait = int(raw)
        elif raw:
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                wait = max(60, int((dt - datetime.now(timezone.utc)).total_seconds()))
            except Exception:
                pass
    _429_STREAK = min(_429_STREAK + 1, 5)
    wait = max(wait, min(900 * (2 ** (_429_STREAK - 1)), 3600))
    _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, _time.time() + min(wait, 3600))


def _tjk_get(url: str, *, timeout=30, headers=None, **kwargs):
    """Doğrudan TJK HTTP çağrısı; istekleri seri yürütür ve 429'da durur."""
    global _LAST_HTTP_AT
    with _HTTP_LOCK:
        remaining = _cooldown_remaining()
        if remaining:
            raise RuntimeError(f"TJK erişim beklemesinde; yaklaşık {remaining // 60 + 1} dakika sonra tekrar deneyin.")
        gap = _MIN_REQUEST_GAP - (_time.monotonic() - _LAST_HTTP_AT)
        if gap > 0:
            _time.sleep(gap)
        response = _HTTP_SESSION.get(url, timeout=timeout, headers=headers, **kwargs)
        _LAST_HTTP_AT = _time.monotonic()
        if response.status_code == 429:
            _start_cooldown(response)
            raise RuntimeError(f"TJK HTTP 429: istekler durduruldu; yaklaşık {_cooldown_remaining() // 60 + 1} dakika beklenmeli.")
        if response.status_code == 403:
            _start_cooldown(response, default=300)
            raise RuntimeError("TJK HTTP 403: erişim geçici olarak sınırlandı.")
        return response


def _get_http_session() -> requests.Session:
    # Geriye dönük uyumluluk; tüm çağrılar ortak oturum kullanır.
    return _HTTP_SESSION


# =========================================================
# ŞEHİR LİSTESİ
# =========================================================

CITY_IDS = {
    "Ankara": 5,
    "Kocaeli": 9,
    "İstanbul": 3,
    "Bursa": 4,
    "İzmir": 2,
    "Adana": 1,
    "Elazığ": 7,
    "Diyarbakır": 6,
    "Şanlıurfa": 8,
    "Antalya": 10,
}


# =========================================================
# YARDIMCI FONKSİYONLAR
# =========================================================

# =========================================================
# HTTP CONNECTION POOL
# =========================================================
# Her tjk thread kendi requests.Session nesnesini kullanır.
# Böylece TCP/TLS bağlantıları mümkün olduğunca yeniden kullanılır;
# veri şeması ve analiz mantığı değişmez.
_SESSION_LOCAL = threading.local()

def _get_http_session() -> requests.Session:
    session = getattr(_SESSION_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({
            "User-Agent": "Race-Intelligence-Streamlit/34",
            "Accept": "application/json,text/plain,*/*",
        })
        _SESSION_LOCAL.session = session
    return session


def normalize_text(value: Any) -> str:
    if value is None:
        return ""

    return " ".join(str(value).replace("\xa0", " ").split()).strip()


def normalize_date(value: Any) -> str:
    """
    Streamlit date_input:
        datetime.date
        veya YYYY-MM-DD

    TJK API:
        YYYY-MM-DD
    """

    if isinstance(value, datetime):
        return value.date().isoformat()

    if isinstance(value, date):
        return value.isoformat()

    text = normalize_text(value)

    if not text:
        return date.today().isoformat()

    # YYYY-MM-DD
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text

    # DD/MM/YYYY
    if len(text) == 10 and text[2] == "/" and text[5] == "/":
        dd = text[0:2]
        mm = text[3:5]
        yyyy = text[6:10]
        return f"{yyyy}-{mm}-{dd}"

    # DD.MM.YYYY
    if len(text) == 10 and text[2] == "." and text[5] == ".":
        dd = text[0:2]
        mm = text[3:5]
        yyyy = text[6:10]
        return f"{yyyy}-{mm}-{dd}"

    return text


def format_date_tr(value: Any) -> str:
    iso = normalize_date(value)

    try:
        y, m, d = iso.split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return iso


# =========================================================
# DOĞRUDAN TJK JSON PROGRAM BAĞLANTISI
# =========================================================

def _tjk_json_date(date_value: Any) -> str:
    return datetime.strptime(normalize_date(date_value), "%Y-%m-%d").strftime("%Y%m%d")


def _first(d: Dict[str, Any], *keys, default=""):
    for key in keys:
        value = d.get(key)
        if value not in (None, "", "-", "—", "–"):
            return value
    return default


def _json_rows(payload: Any) -> List[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "hipodromlar", "hippodromes", "venues", "program", "kosular", "RACE"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _race_records(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("kosular", "KOSULAR", "races", "RACE", "data", "program"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                return [x for x in value.values() if isinstance(x, dict)]
    return []


def _canonical_city_name(value: Any) -> str:
    s = normalize_text(value)
    s = re.sub(r"\\s+Hipodromu\\s*$", "", s, flags=re.I)
    key = (s.lower().replace("ı", "i").replace("ş", "s").replace("ğ", "g")
           .replace("ü", "u").replace("ö", "o").replace("ç", "c"))
    aliases = {
        "ankara": "Ankara", "kocaeli": "Kocaeli", "istanbul": "İstanbul",
        "bursa": "Bursa", "izmir": "İzmir", "adana": "Adana",
        "elazig": "Elazığ", "diyarbakir": "Diyarbakır",
        "sanliurfa": "Şanlıurfa", "antalya": "Antalya",
    }
    return aliases.get(key, s)


def _discover_tjk_venues(date_value: Any, timeout: int = 25) -> List[str]:
    iso = normalize_date(date_value)
    with _CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get(iso)
        if cached and _time.time() - cached[0] < _DISCOVERY_TTL:
            return list(cached[1])

    url = f"{TJK_JSON_BASE}program/{_tjk_json_date(iso)}/yarislar.json"
    response = _tjk_get(url, timeout=timeout, headers={
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://ebayi.tjk.org/",
    })
    response.raise_for_status()
    payload = response.json()

    venues: List[str] = []
    venue_keys: Dict[str, str] = {}
    for item in _json_rows(payload):
        if not isinstance(item, dict):
            continue
        raw_city = _first(item, "YER", "yer", "AD", "ad", "KEY", "key")
        city = _canonical_city_name(raw_city)
        key = normalize_text(_first(item, "KEY", "key"))
        if city in CITY_IDS and key:
            if city not in venues:
                venues.append(city)
            venue_keys[city] = key

    if not venues:
        raise RuntimeError(f"TJK {iso} tarihli yarislar.json içinde hipodrom kaydı bulunamadı.")

    with _CACHE_LOCK:
        _DISCOVERY_CACHE[iso] = (_time.time(), venues)
        # Anahtarları tarih+şehir bazında sakla; tarih değişince eski KEY kullanılmaz.
        for city, key in venue_keys.items():
            _DISCOVERY_CACHE[(iso, city)] = (_time.time(), key)
    return venues


def _map_tjk_json_horse(horse: Dict[str, Any]) -> Dict[str, Any]:
    h = dict(horse)
    # KOD atın TJK kimliğidir; KEY koşucu/katılımcı anahtarı olabilir.
    h["atId"] = str(_first(h, "KOD", "ATID", "AtId", "atId", "horseId", "id", default=""))
    h["name"] = _first(h, "AD", "ATADI", "AtAdi", "name", "horseName")
    h["no"] = _first(h, "NO", "S", "NUMARA", "number", "no")
    h["age"] = _first(h, "YAS", "YAŞ", "age", "yas")
    h["weight"] = _first(h, "KILO", "SIKLET", "SİKLET", "weight")
    h["jockey"] = _first(h, "JOKEYADI", "JOKEY", "Jokey", "jockey")
    h["trainer"] = _first(h, "ANTRENORADI", "ANT", "ANTRENOR", "trainer")
    h["owner"] = _first(h, "SAHIPADI", "SAHIP", "owner")
    h["hp"] = _first(h, "HP", "HANDIKAP", "hp")
    h["last6"] = _first(h, "SON6", "SON6Y", "SON_ALTI", "last6")
    h["form"] = _first(h, "FORMA", "FORM", "form", default=h["last6"])
    h["agf"] = _first(h, "AGF1", "AGF", "agf")
    h["odds"] = _first(h, "GANYAN", "GNY", "ODDS", "odds")
    h["st"] = _first(h, "START", "ST", "KULVAR", "st")
    h["kgs"] = _first(h, "KGS", "kgs")
    return h


def _map_tjk_json_race(race: Dict[str, Any], index: int):
    raw_horses = _first(race, "atlar", "ATLAR", "horses", "AT", default=[])
    if isinstance(raw_horses, dict):
        raw_horses = list(raw_horses.values())
    horses = [_map_tjk_json_horse(h) for h in raw_horses if isinstance(h, dict)] if isinstance(raw_horses, list) else []
    if not horses:
        return None
    no = _first(race, "NO", "KOSUNO", "KOSU_NO", "no", default=index)
    distance = _first(race, "MESAFE", "DISTANCE", "distance")
    surface = _first(race, "PISTADI_TR", "PIST", "PİST", "SURFACE", "surface")
    race_name = _first(race, "KOSUADI", "AD", "KOSU_ADI", "name", default=f"Koşu {no}")
    return {
        **race,
        "no": no,
        "time": _first(race, "SAAT", "TIME", "time"),
        "name": race_name,
        "distance": distance,
        "surface": surface,
        "meta": {
            "distance": distance, "surface": surface, "raceName": race_name,
            "raceType": _first(race, "CINSDETAY_TR", "GRUP_TR", "KOSUTIPI", "raceType"),
            "detail": _first(race, "BILGI_TR", "BILGI", "ACIKLAMA"),
        },
        "horses": horses,
    }


def fetch_tjk(date_value: Any, city: str, timeout: int = 45) -> Dict[str, Any]:
    iso = normalize_date(date_value)
    city = _canonical_city_name(city)
    if city not in CITY_IDS:
        raise ValueError(f"Bilinmeyen hipodrom: {city}")

    cache_key = (iso, city)
    with _CACHE_LOCK:
        cached = _PROGRAM_CACHE.get(cache_key)
        if cached and _time.time() - cached[0] < _PROGRAM_TTL:
            return dict(cached[1])

    # Bu tarihin hipodrom KEY bilgisini mutlaka aynı tarihli index'ten al.
    with _CACHE_LOCK:
        venue_entry = _DISCOVERY_CACHE.get((iso, city))
    if not venue_entry:
        _discover_tjk_venues(iso, timeout=min(timeout, 25))
        with _CACHE_LOCK:
            venue_entry = _DISCOVERY_CACHE.get((iso, city))
    venue_key = venue_entry[1] if venue_entry else None
    if not venue_key:
        raise RuntimeError(f"{iso} tarihinde {city} hipodromu TJK program listesinde bulunamadı.")

    url = f"{TJK_JSON_BASE}program/{_tjk_json_date(iso)}/full/{venue_key}.json"
    response = _tjk_get(url, timeout=timeout, headers={
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://ebayi.tjk.org/",
    })
    response.raise_for_status()
    payload = response.json()
    races = []
    for index, raw in enumerate(_race_records(payload), 1):
        mapped = _map_tjk_json_race(raw, index)
        if mapped:
            races.append(mapped)
    races.sort(key=lambda r: int(r["no"]) if str(r.get("no", "")).isdigit() else 999)
    if not races:
        raise RuntimeError(f"TJK {city} için {iso} tarihli JSON içinde koşu/at kaydı bulunamadı.")

    result = {
        "ok": True, "source": "TJK ebayi JSON (doğrudan)", "date": iso,
        "city": city, "status": response.status_code, "sourceUrl": response.url,
        "raceCount": len(races), "horseCount": sum(len(r["horses"]) for r in races),
        "races": races,
    }
    with _CACHE_LOCK:
        _PROGRAM_CACHE[cache_key] = (_time.time(), result)
    return result


def fetch_worker(date_value: Any, city: str, timeout: int = 45) -> Dict[str, Any]:
    """Eski app.py çağrılarıyla uyumluluk; bağlantı doğrudan TJK'ya yapılır."""
    return fetch_tjk(date_value, city, timeout)


def get_program(date_value: Any, city: str) -> Dict[str, Any]:
    iso_date = normalize_date(date_value)
    city = _canonical_city_name(city)
    data = fetch_tjk(iso_date, city)
    races = data.get("races", [])
    total_horses = sum(len(r.get("horses", [])) for r in races if isinstance(r, dict))
    result = {
        "ok": True, "source": data.get("source", "TJK Günlük Yarış Programı"),
        "date": iso_date, "date_tr": format_date_tr(iso_date), "city": city,
        "races": races, "race_count": len(races), "raceCount": len(races),
        "total_horses": total_horses, "horse_count": total_horses,
        "horseCount": total_horses, "status": data.get("status"),
        "source_url": data.get("sourceUrl", ""),
        "debug": {
            "transport": "Doğrudan TJK JSON",
            "date": iso_date, "city": city, "city_id": CITY_IDS.get(city),
            "race_count": len(races), "total_horse_count": total_horses,
            "source_url": data.get("sourceUrl", ""),
        },
    }
    return normalize_program(result)


def normalize_horse(horse: Dict[str, Any]) -> Dict[str, Any]:
    """
    TJK JSON -> Streamlit ortak at şeması.

    TJK'nın döndürdüğü alanlar korunur; ayrıca app.py'nin
    kullandığı V34 alan adları da oluşturulur.
    """
    if not isinstance(horse, dict):
        return {}

    result = dict(horse)

    # Ortak / TJK alanları
    result["name"] = (
        result.get("name")
        or result.get("horse")
        or result.get("horseName")
        or result.get("At İsmi")
        or ""
    )

    result["no"] = (
        result.get("no")
        or result.get("number")
        or result.get("numara")
        or result.get("s")
        or result.get("S")
        or ""
    )

    result["age"] = (
        result.get("age")
        or result.get("yas")
        or result.get("Yaş")
        or ""
    )

    result["weight"] = (
        result.get("weight")
        or result.get("siklet")
        or result.get("Sıklet")
        or result.get("kilo")
        or ""
    )

    result["jockey"] = (
        result.get("jockey")
        or result.get("jokey")
        or result.get("Jokey")
        or result.get("jockeyName")
        or ""
    )

    result["hp"] = (
        result.get("hp")
        or result.get("HP")
        or result.get("rating")
        or result.get("RT")
        or ""
    )

    result["last6"] = (
        result.get("last6")
        or result.get("son6")
        or result.get("Son 6 Y.")
        or result.get("lastSix")
        or ""
    )

    result["agf"] = (
        result.get("agf")
        or result.get("AGF")
        or ""
    )

    # AGF ile ganyan/odds birbirine karıştırılmaz.
    result["odds"] = (
        result.get("odds")
        or result.get("Gny")
        or ""
    )

    result["st"] = (
        result.get("st")
        or result.get("St")
        or result.get("start")
        or ""
    )

    result["kgs"] = (
        result.get("kgs")
        or result.get("KGS")
        or ""
    )

    result["form"] = (
        result.get("form")
        or result.get("Forma")
        or result.get("last6")
        or ""
    )

    result["trainer"] = (
        result.get("trainer")
        or result.get("antrenor")
        or result.get("Antrenörü")
        or result.get("trainerName")
        or ""
    )

    result["owner"] = (
        result.get("owner")
        or result.get("sahip")
        or result.get("Sahip")
        or result.get("ownerName")
        or ""
    )

    # Gerçek TJK at kimliğini standartlaştır.
    # ÖNEMLİ: program numarası (no) hiçbir zaman atId yerine kullanılmaz.
    at_id = (
        result.get("atId")
        or result.get("at_id")
        or result.get("horseId")
        or result.get("horse_id")
        or result.get("horseKey")
        or result.get("horse_key")
        or result.get("id")
        or result.get("Id")
        or ""
    )
    if at_id not in (None, ""):
        result["atId"] = str(at_id)
        result["at_id"] = str(at_id)

    # app.py'nin kullandığı V34 alan adları
    result["at_ismi"] = result["name"]
    result["numara"] = result["no"]
    result["yas"] = result["age"]
    result["siklet"] = result["weight"]
    result["jokey"] = result["jockey"]

    return result


def normalize_program(program: Dict[str, Any]) -> Dict[str, Any]:
    """
    TJK yarış şemasını app.py'nin beklediği ortak şemaya çevirir.
    TJK verisinin orijinal alanları korunur.
    """
    if not isinstance(program, dict):
        return {
            "ok": False,
            "races": [],
            "race_count": 0,
            "total_horses": 0,
        }

    races = program.get("races", [])
    if not isinstance(races, list):
        races = []

    normalized_races = []

    for index, race in enumerate(races, start=1):
        if not isinstance(race, dict):
            continue

        item = dict(race)

        meta = item.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        item["meta"] = meta

        race_no = (
            item.get("race_number")
            or item.get("no")
            or item.get("number")
            or index
        )

        race_time = (
            item.get("race_time")
            or item.get("time")
            or meta.get("time")
            or ""
        )

        distance = (
            item.get("distance")
            or meta.get("distance")
            or ""
        )

        surface = (
            item.get("surface")
            or meta.get("surface")
            or ""
        )

        condition = (
            item.get("condition")
            or meta.get("condition")
            or meta.get("detail")
            or meta.get("raceName")
            or ""
        )

        horses = item.get("horses", [])
        if not isinstance(horses, list):
            horses = []

        normalized_horses = [
            normalize_horse(h)
            for h in horses
            if isinstance(h, dict)
        ]

        # TJK alanlarını koru + app.py uyumlu alanları ekle
        item["race_number"] = race_no
        item["race_time"] = race_time
        item["distance"] = distance
        item["surface"] = surface
        item["condition"] = condition
        item["no"] = race_no
        item["time"] = race_time
        item["horses"] = normalized_horses

        normalized_races.append(item)

    program["races"] = normalized_races

    program["race_count"] = len(normalized_races)
    program["raceCount"] = len(normalized_races)

    total = sum(len(r["horses"]) for r in normalized_races)

    program["total_horses"] = total
    program["horse_count"] = total
    program["horseCount"] = total

    # Doğrudan TJK bağlantısını debug ekranında göster
    debug = program.get("debug")
    if not isinstance(debug, dict):
        debug = {}

    debug.setdefault("transport", "Doğrudan TJK JSON")
    debug["city_id"] = CITY_IDS.get(program.get("city"))
    debug["race_count"] = len(normalized_races)
    debug["total_horse_count"] = total
    debug["horses_per_race"] = {
        str(r.get("race_number", i + 1)): len(r.get("horses", []))
        for i, r in enumerate(normalized_races)
    }

    program["debug"] = debug

    return program


def get_supported_cities() -> List[str]:
    return list(CITY_IDS.keys())


def get_city_id(city: str) -> int:
    city = normalize_text(city)

    if city not in CITY_IDS:
        raise ValueError(
            f"Bilinmeyen hipodrom: {city}"
        )

    return CITY_IDS[city]



def get_active_cities(date_value: Any) -> List[str]:
    """Yalnızca seçilen tarihin TJK JSON listesinde bulunan hipodromları döndürür."""
    try:
        return _discover_tjk_venues(date_value)
    except Exception:
        return []


def tjk_health() -> Dict[str, Any]:
    """Geriye dönük isim uyumluluğu; doğrudan TJK JSON index bağlantısını sınar."""
    try:
        iso = date.today().isoformat()
        url = f"{TJK_JSON_BASE}program/{_tjk_json_date(iso)}/yarislar.json"
        response = _tjk_get(url, timeout=15, headers={"Accept": "application/json", "Referer": "https://ebayi.tjk.org/"})
        response.raise_for_status()
        return {"ok": True, "status": response.status_code, "source": url}
    except Exception as exc:
        return {"ok": False, "status": 0, "error": str(exc)}


def worker_health() -> Dict[str, Any]:
    """Eski app.py çağrıları için uyumluluk; kontrol doğrudan TJK'ya yapılır."""
    return tjk_health()


# =========================================================
# GERÇEK AT GEÇMİŞİ / GALOP VERİSİ
# =========================================================

def _clean_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, str):
        return " ".join(value.replace("\xa0", " ").split()).strip()
    return value


def _first_nonempty(d: Dict[str, Any], keys: List[str], default: Any = "") -> Any:
    for key in keys:
        if key in d and d.get(key) not in (None, "", "-", "—", "–"):
            return _clean_value(d.get(key))
    return default


_HISTORY_KEYS = {
    "date": ["date", "tarih", "Tarih", "Date"],
    "city": ["city", "şehir", "sehir", "hipodrom", "Hipodrom", "Hipo"],
    "distance": ["distance", "mesafe", "Msf", "msf", "Msf."],
    "surface": ["surface", "pist", "Pist", "track", "zemin", "Surface"],
    "post": ["post", "start", "St", "st", "kulvar", "Kulvar"],
    "time": ["time", "derece", "Derece", "finishTime", "süre", "Sure"],
    "weight": ["weight", "kilo", "Kilo", "siklet", "Sıklet"],
    "jockey": ["jockey", "jokey", "Jokey", "jockeyName"],
    "group": ["group", "grup", "Grup"],
    "raceName": ["raceName", "race_name", "kosu", "Koşu", "Koşu Adı", "race"],
    "raceType": ["raceType", "race_type", "kosuTuru", "Koşu Türü", "type", "tur"],
    "trainer": ["trainer", "antrenor", "Antrenör", "Antrenörü", "trainerName"],
    "owner": ["owner", "sahip", "Sahip", "ownerName"],
    "hp": ["hp", "HP", "handicap", "handikap", "RT", "rt"],
    "prize": ["prize", "ikramiye", "Ikramiye", "İkramiye", "Kazanç", "kazanc", "earnings", "earning", "prizeAmount", "prize_amount"],
    "l20": ["l20", "L20", "son20", "Son20"],
    "place": ["place", "sira", "Sıra", "S", "finish", "rank", "dereceSirasi"],
}


def _normalize_history_row(row: Any) -> Dict[str, Any] | None:
    """TJK/TJK geçmiş satırını BİZİM SKOR'un ortak şemasına çevirir."""
    if isinstance(row, dict):
        src = dict(row)
        out = dict(row)
        for target, aliases in _HISTORY_KEYS.items():
            value = _first_nonempty(src, aliases, "")
            if value not in (None, ""):
                out[target] = value
        # Bazı TJK sürümlerinde yalnızca 'finish' veya 'S' bulunur.
        if not out.get("place"):
            out["place"] = _first_nonempty(src, ["finish", "S", "sira", "siraNo", "rank"], "")
        return out

    if isinstance(row, (list, tuple)):
        # TJK AtKosuBilgileri tablosunun bilinen kolon sırası.
        cols = [
            "date", "city", "distance", "surface", "post", "time",
            "weight", "jockey", "group", "raceName", "raceType",
            "trainer", "owner", "hp", "prize", "l20",
        ]
        vals = list(row)
        if len(vals) < 3:
            return None
        out = {cols[i]: _clean_value(vals[i]) for i in range(min(len(vals), len(cols)))}
        # Bazı tablolar sıralamayı ayrıca taşıyabilir.
        if len(vals) > 16:
            out["place"] = _clean_value(vals[16])
        return out
    return None


def _extract_history_payload(data: Any) -> List[Dict[str, Any]]:
    """JSON cevabındaki history/rows/items/results/data katmanlarını esnekçe bulur."""
    candidates: List[Any] = []

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 5:
            return
        if isinstance(obj, dict):
            for key in ("history", "History", "rows", "Rows", "items", "Items",
                        "results", "Results", "data", "Data"):
                value = obj.get(key)
                if isinstance(value, list):
                    candidates.append(value)
                elif isinstance(value, dict):
                    walk(value, depth + 1)
            # history doğrudan tek nesne olarak gelirse
            if any(k in obj for k in ("date", "tarih", "Tarih", "distance", "mesafe", "Derece", "derece")):
                candidates.append([obj])
        elif isinstance(obj, list):
            candidates.append(obj)
            for item in obj[:5]:
                if isinstance(item, (dict, list)):
                    walk(item, depth + 1)

    walk(data)

    best: List[Dict[str, Any]] = []
    for cand in candidates:
        rows = []
        for raw in cand:
            nr = _normalize_history_row(raw)
            if nr:
                rows.append(nr)
        if len(rows) > len(best):
            best = rows
    return best


def _money_to_float(value: Any) -> float:
    if value in (None, "", "-", "—", "–"):
        return 0.0
    s = str(value).strip().replace("₺", "").replace("TL", "").replace("tl", "").strip()
    # 1.234.567,89 -> 1234567.89
    if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    try:
        return float(m.group(0)) if m else 0.0
    except Exception:
        return 0.0


def _earnings_from_history(history: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = 0.0
    year = 0.0
    current_year = date.today().year
    for row in history:
        prize = _first_nonempty(row, _HISTORY_KEYS["prize"], "")
        amount = _money_to_float(prize)
        total += amount
        ds = str(_first_nonempty(row, _HISTORY_KEYS["date"], ""))
        if str(current_year) in ds:
            year += amount
    return {"total": total if total > 0 else None, "year": year if year > 0 else None}


def _merge_history(primary: List[Dict[str, Any]], fallback: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Aynı yarışları tarih+şehir+mesafe+derece ile tekilleştirerek birleştirir."""
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in (primary or []) + (fallback or []):
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("date") or row.get("tarih") or ""),
            str(row.get("city") or row.get("şehir") or ""),
            str(row.get("distance") or row.get("mesafe") or ""),
            str(row.get("time") or row.get("derece") or ""),
            str(row.get("place") or row.get("S") or row.get("sira") or ""),
        )
        if key == ("", "", "", "", ""):
            key = ("raw", repr(sorted(row.items()))[:500])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out



class _TJKTableParser:
    """TJK HTML tablosunu stdlib ile parse eder; BeautifulSoup gerektirmez."""
    def __init__(self):
        from html.parser import HTMLParser
        self.rows = []
        self._row = None
        self._cell = None
        self._buf = []
        self._href = ""

    def feed(self, html_text: str):
        from html.parser import HTMLParser
        outer = self

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                tag = tag.lower()
                if tag == "tr":
                    outer._row = []
                elif tag in ("td", "th") and outer._row is not None:
                    outer._cell = {"text": [], "href": ""}
                    outer._buf = []
                elif tag == "a" and outer._cell is not None:
                    for k, v in attrs:
                        if k.lower() == "href":
                            outer._cell["href"] = v or ""

            def handle_data(self, data):
                if outer._cell is not None:
                    outer._cell["text"].append(data)

            def handle_endtag(self, tag):
                tag = tag.lower()
                if tag in ("td", "th") and outer._cell is not None and outer._row is not None:
                    txt = " ".join("".join(outer._cell["text"]).split())
                    outer._row.append((txt, outer._cell.get("href", "")))
                    outer._cell = None
                elif tag == "tr" and outer._row is not None:
                    if outer._row:
                        outer.rows.append(outer._row)
                    outer._row = None

        # HTMLParser.feed() None döndürür; gerçek satırlar self.rows içindedir.
        # Eski kod feed() dönüşünü rows olarak aldığı için rows=None oluyor ve
        # doğrudan TJK fallback'i hiç parse edilemiyordu.
        P(convert_charrefs=True).feed(html_text or "")
        return self.rows


def _direct_tjk_history(at_id: str, timeout: int = 25) -> List[Dict[str, Any]]:
    """TJK AtKosuBilgileri sayfasını doğrudan okuyup ortak geçmiş şemasına çevirir.

    TJK'nin gerçek AtKosuBilgileri tablosu 2026 sürümünde tipik olarak şu sıradadır:
    Tarih, Şehir, Msf, Pist, S, Derece, Sıklet, Takı, Jokey, St, Gny,
    Grup, K. No-K. Adı, Kcins, Ant., Sahip, HP, Ikramiye, S20.

    Buradaki kritik nokta: ``S`` bitiriş sırasıdır, ``St`` ise start/kulvardır.
    Eski parser bu iki alanı karıştırıyor ve 16 kolonluk eski şemaya zorladığı
    için geçmiş verisini BİZİM SKOR'a kullanılabilir biçimde aktaramıyordu.
    """
    urls = [
        f"https://www.tjk.org/TR/kurumsal/Query/ConnectedPage/AtKosuBilgileri?1=1&QueryParameter_AtId={at_id}",
        f"https://www.tjk.org/TR/map/Query/ConnectedPage/AtKosuBilgileri?1=1&QueryParameter_AtId={at_id}",
        f"https://www.tjk.org/TR/YarisSever/Query/ConnectedPage/AtKosuBilgileri?1=1&QueryParameter_AtId={at_id}",
    ]
    last_error = None

    def norm_header(x: str) -> str:
        x = _clean_value(x).lower()
        x = (x.replace("ı", "i").replace("ş", "s").replace("ğ", "g")
               .replace("ü", "u").replace("ö", "o").replace("ç", "c"))
        x = re.sub(r"[^a-z0-9]+", "", x)
        return x

    header_alias = {
        "tarih": "date", "sehir": "city", "msf": "distance", "mesafe": "distance",
        "pist": "surface", "s": "place", "derece": "time", "siklet": "weight",
        "taki": "equipment", "jokey": "jockey", "st": "post", "gny": "odds",
        "grup": "group", "knokko": "raceName", "kno-kadi": "raceName",
        "kno-kadi": "raceName", "kcins": "raceType", "ant": "trainer",
        "ant": "trainer", "sahip": "owner", "hp": "hp", "ikramiye": "prize",
        "s20": "l20",
    }

    for url in urls:
        try:
            response = _tjk_get(
                url,
                timeout=timeout,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://www.tjk.org/",
                    "Cache-Control": "no-cache",
                },
            )
            if response.status_code >= 400:
                last_error = RuntimeError(f"TJK HTTP {response.status_code}")
                continue

            parser = _TJKTableParser()
            rows = parser.feed(response.text or "")
            parsed: List[Dict[str, Any]] = []
            header_idx = None
            header_map: Dict[int, str] = {}

            # Önce gerçek başlık satırını bul.
            for ri, cells in enumerate(rows):
                texts = [_clean_value(c[0]) for c in cells]
                norms = [norm_header(x) for x in texts]
                if "tarih" in norms and ("derece" in norms or "pist" in norms) and ("ikramiye" in norms or "hp" in norms):
                    header_idx = ri
                    for ci, h in enumerate(norms):
                        if h in header_alias:
                            header_map[ci] = header_alias[h]
                    break

            for ri, cells in enumerate(rows):
                if header_idx is not None and ri <= header_idx:
                    continue
                texts = [_clean_value(c[0]) for c in cells]
                if len(texts) < 8:
                    continue
                first = str(texts[0] if texts else "")
                if not re.search(r"\d{1,2}[./]\d{1,2}[./]20\d{2}", first):
                    continue

                row: Dict[str, Any] = {}
                if header_map:
                    for ci, key in header_map.items():
                        if ci < len(texts):
                            row[key] = texts[ci]
                else:
                    # Fallback: güncel TJK tablosunun bilinen 19 kolon sırası.
                    cols = [
                        "date", "city", "distance", "surface", "place", "time", "weight",
                        "equipment", "jockey", "post", "odds", "group", "raceName", "raceType",
                        "trainer", "owner", "hp", "prize", "l20",
                    ]
                    row = {cols[i]: texts[i] for i in range(min(len(cols), len(texts)))}

                nr = _normalize_history_row(row)
                if nr and nr.get("date"):
                    parsed.append(nr)

            if parsed:
                return parsed
            last_error = RuntimeError("TJK geçmiş tablosu bulundu ancak yarış satırı ayrıştırılamadı")
        except Exception as exc:
            last_error = exc
            if _cooldown_remaining():
                break

    if last_error:
        raise last_error
    return []

def get_horse_history(at_id: Any, timeout: int = 45) -> Dict[str, Any]:
    if at_id in (None, ""):
        return {"ok": False, "history": [], "error": "atId yok"}
    try:
        history = _direct_tjk_history(str(at_id), timeout=min(timeout, 25))
        return {
            "ok": bool(history), "history": history, "historyCount": len(history),
            "earnings": _earnings_from_history(history),
            "historySource": "TJK AtKosuBilgileri (doğrudan)",
            "atId": str(at_id),
        }
    except Exception as exc:
        return {"ok": False, "history": [], "historyCount": 0, "error": str(exc)}


def get_horse_workouts(horse: str, timeout: int = 45) -> Dict[str, Any]:
    """TJK idman istatistikleri sayfasını doğrudan okuyup satırları döndürür."""
    horse_name = normalize_text(horse)
    if not horse_name:
        return {"ok": False, "workouts": [], "error": "At adı yok"}
    urls = [
        f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?1=1&QueryParameter_ATADI={quote(horse_name)}",
        f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?1=1&QueryParameter_AtAdi={quote(horse_name)}",
    ]
    last_error = None
    for url in urls:
        try:
            response = _tjk_get(url, timeout=min(timeout, 30), headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": f"{TJK_BASE}/",
            })
            response.raise_for_status()
            rows = _TJKTableParser().feed(response.text or "")
            workouts = []
            for cells in rows:
                values = [_clean_value(c[0]) for c in cells]
                if len(values) >= 2 and any(values):
                    workouts.append({"values": values, "date": values[0], "raw": values})
            if workouts:
                return {"ok": True, "workouts": workouts, "workoutCount": len(workouts),
                        "workoutSource": "TJK IdmanIstatistikleri (doğrudan)"}
            last_error = RuntimeError("TJK idman sayfası açıldı ancak galop satırı ayrıştırılamadı.")
        except Exception as exc:
            last_error = exc
            # 403/429 ortak cooldown başlattıysa alternatif URL'yi deneme.
            if _cooldown_remaining():
                break
    return {"ok": False, "workouts": [], "error": str(last_error or "TJK galop verisi bulunamadı.")}


def get_horse_enrichment(
    at_id: Any, horse: str, timeout: int = 30, target_date: Any = None,
    target_city: str = "", target_distance: Any = None, target_surface: str = "",
    target_class: str = "",
) -> Dict[str, Any]:
    """At geçmişi ve galoplarını doğrudan TJK'dan, seri ve ortak limit kontrolüyle alır."""
    # Aynı at için iki eşzamanlı TJK isteği üretme; 429 riskini azalt.
    history_data = get_horse_history(at_id, timeout=timeout)
    workout_data = get_horse_workouts(horse, timeout=timeout)
    history = history_data.get("history", []) if isinstance(history_data, dict) else []
    workouts = workout_data.get("workouts", []) if isinstance(workout_data, dict) else []
    history = history if isinstance(history, list) else []
    workouts = workouts if isinstance(workouts, list) else []
    errors = []
    if not history and history_data.get("error"):
        errors.append(f"history: {history_data['error']}")
    if not workouts and workout_data.get("error"):
        errors.append(f"workouts: {workout_data['error']}")
    result = {
        "ok": bool(history or workouts), "history": history, "workouts": workouts,
        "historyCount": len(history), "workoutCount": len(workouts),
        "earnings": history_data.get("earnings") or _earnings_from_history(history),
        "historySource": history_data.get("historySource", "TJK doğrudan"),
    }
    if at_id not in (None, ""):
        result["atId"] = str(at_id)
    if errors:
        result["error"] = " | ".join(errors)
    return result


# =========================================================
# GERİYE DÖNÜK UYUMLULUK
# =========================================================

def fetch_program(
    date_value: Any,
    city: str,
) -> Dict[str, Any]:

    return normalize_program(
        get_program(
            date_value,
            city,
        )
    )


def load_program(
    date_value: Any,
    city: str,
) -> Dict[str, Any]:

    return normalize_program(
        get_program(
            date_value,
            city,
        )
    )
