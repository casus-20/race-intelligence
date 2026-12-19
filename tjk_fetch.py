import requests
import os
import re
import json
import hashlib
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

# Tüm TJK kaynakları (program, geçmiş, galop) aynı requests.Session ile çağrılır.
# Program JSON'u ebayi.tjk.org, geçmiş/galop HTML sayfaları www.tjk.org üzerindedir.
_HTTP_SESSION = requests.Session()
# Kullanıcının verdiği tarayıcı/AJAX başlıkları tüm TJK isteklerinde ortaktır.
_HTTP_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://tjk.org",
})
_HTTP_LOCK = threading.RLock()
_WARMED_HOSTS = set()
_DISCOVERY_CACHE: Dict[str, Any] = {}
_PROGRAM_CACHE: Dict[Any, Any] = {}
_CACHE_LOCK = threading.RLock()
_DISCOVERY_TTL = 300
_PROGRAM_TTL = 180
_TJK_CACHE_DIR = os.path.join(os.getenv("TMPDIR", "/tmp"), "race_intelligence_tjk_cache")
_TJK_DATA_TTL = 3 * 60 * 60
_AT_DATA_CACHE_LOCK = threading.RLock()


def _at_data_cache_file(kind: str, at_id: Any) -> str:
    """Geçmiş ve galop için birbirinden bağımsız, AtId bazlı önbellek yolu."""
    os.makedirs(_TJK_CACHE_DIR, exist_ok=True)
    raw = f"{str(kind).strip().lower()}:{str(at_id).strip()}"
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return os.path.join(_TJK_CACHE_DIR, f"at_{key}.json")


def _load_at_data_cache(kind: str, at_id: Any):
    """Yalnızca başarılı ve süresi dolmamış TJK verisini döndürür."""
    if at_id in (None, ""):
        return None
    path = _at_data_cache_file(kind, at_id)
    try:
        with _AT_DATA_CACHE_LOCK:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        if not isinstance(payload, dict) or not payload.get("ok"):
            return None
        saved_at = float(payload.get("_cached_at", 0) or 0)
        if saved_at <= 0 or (_time.time() - saved_at) > _TJK_DATA_TTL:
            return None
        payload.pop("_cached_at", None)
        return payload
    except (OSError, ValueError, TypeError):
        return None


def _save_at_data_cache(kind: str, at_id: Any, payload: Dict[str, Any]) -> None:
    """Başarılı TJK yanıtını atomik biçimde kaydeder; hata/boş yanıtı saklamaz."""
    if at_id in (None, "") or not isinstance(payload, dict) or not payload.get("ok"):
        return
    path = _at_data_cache_file(kind, at_id)
    data = dict(payload)
    data["_cached_at"] = _time.time()
    tmp_path = path + f".{os.getpid()}.tmp"
    try:
        with _AT_DATA_CACHE_LOCK:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_path, path)
    except OSError:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass



def _cooldown_remaining() -> int:
    # Yerel bekleme yok; TJK'nın açık uç noktalarına her çağrıda doğrudan gidilir.
    return 0


def _start_cooldown(response=None, default=0):
    # Geriye dönük uyumluluk: yerel cooldown kaydı oluşturulmaz.
    return None


def _tjk_get(url: str, *, timeout=30, headers=None, **kwargs):
    """Program/geçmiş/galop isteklerini tek çerezli oturumla doğrudan TJK'ya yollar."""
    from urllib.parse import urlparse
    host = urlparse(url).netloc.lower()
    request_headers = dict(headers or {})
    # www.tjk.org HTML sayfaları için tarayıcıdaki gibi önce ana sayfa oturumu al.
    # Bu bir bekleme/retry değildir; yalnızca çerez/oturum kurulumu için tek GET'tir.
    if host == "www.tjk.org" and host not in _WARMED_HOSTS:
        with _HTTP_LOCK:
            if host not in _WARMED_HOSTS:
                try:
                    _HTTP_SESSION.get(
                        "https://tjk.org", timeout=min(timeout, 15),
                        headers={
                            "User-Agent": _HTTP_SESSION.headers.get("User-Agent", ""),
                            "Accept": _HTTP_SESSION.headers.get("Accept", ""),
                            "Accept-Language": _HTTP_SESSION.headers.get("Accept-Language", ""),
                            "Referer": "https://tjk.org",
                        },
                    )
                except requests.RequestException:
                    pass
                _WARMED_HOSTS.add(host)
    request_headers["User-Agent"] = _HTTP_SESSION.headers.get("User-Agent", "")
    request_headers.setdefault("Accept-Language", "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7")
    if host in ("www.tjk.org", "tjk.org"):
        request_headers["Referer"] = "https://tjk.org"
    # Çağrı noktalarından gelen eski HTML Accept başlıklarını da ortak
    # oturumdaki kullanıcının belirttiği AJAX başlığıyla tutarlı hale getir.
    request_headers["Accept"] = _HTTP_SESSION.headers.get(
        "Accept", "application/json, text/javascript, */*; q=0.01"
    )
    # requests.Session çerez havuzu ve bağlantı adaptörleri eşzamanlı
    # kullanımlarda bazı TJK yanıtlarının/çerez güncellemelerinin karışmasına
    # neden olabilir. Program, geçmiş ve galop aynı oturumu kullandığından
    # gerçek GET işlemini de ortak kilitle seri hale getir. Bu bir bekleme
    # süresi veya retry değildir; istekler sırayla, hemen gönderilir.
    with _HTTP_LOCK:
        response = _HTTP_SESSION.get(url, timeout=timeout, headers=request_headers, **kwargs)
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "")
        detail = f" TJK Retry-After: {retry_after}." if retry_after else ""
        preview = normalize_text(response.text[:180]) if response.text else ""
        raise RuntimeError(f"TJK HTTP 429 döndürdü; istek TJK sunucusunda reddedildi.{detail} {preview}")
    if response.status_code == 403:
        raise RuntimeError("TJK HTTP 403 döndürdü; erişim TJK sunucusunda reddedildi.")
    response.raise_for_status()
    return response


def _get_http_session() -> requests.Session:
    # Tek oturum: program, geçmiş ve galop aynı çerez havuzunu kullanır.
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


def _key_norm(value: Any) -> str:
    text = normalize_text(value).lower()
    text = (text.replace("ı", "i").replace("ş", "s").replace("ğ", "g")
                .replace("ü", "u").replace("ö", "o").replace("ç", "c"))
    return re.sub(r"[^a-z0-9]+", "", text)

def _first_anycase(d: Dict[str, Any], *keys, default=""):
    """TJK JSON alanlarını büyük/küçük harf ve Türkçe karakter farkıyla bulur."""
    if not isinstance(d, dict):
        return default
    wanted = {_key_norm(k) for k in keys}
    for key, value in d.items():
        if _key_norm(key) in wanted and value not in (None, "", "-", "—", "–"):
            return value
    return default

def _join_origin_fields(horse: Dict[str, Any]) -> str:
    """TJK baba-anne/anne babası alanlarını tek, kayıpsız orijin metnine çevirir."""
    full = _first_anycase(
        horse, "ORIJIN", "ORIGIN", "PEDIGREE", "BABA_ANNE", "BABAANNE",
        "ORIJINBILGISI", "ORIGININFO", "PEDIGREEINFO", "BABA-ANNE", default=""
    )
    if full:
        return normalize_text(full)
    sire = _first_anycase(horse, "BABAADI", "BABA_ADI", "BABA", "SIRE", "FATHER", "SIRENAME", default="")
    dam = _first_anycase(horse, "ANNEADI", "ANNE_ADI", "ANNE", "DAM", "MOTHER", "DAMNAME", default="")
    damsire = _first_anycase(
        horse, "ANNEBABASI", "ANNE_BABASI", "ANNEBABASIADI", "ANNE_BABASI_ADI",
        "DAMSIRe", "DAMSIRE", "BROODMARE_SIRE", "MOTHERSIRE", default=""
    )
    sire, dam, damsire = map(normalize_text, (sire, dam, damsire))
    if sire and dam:
        return f"{sire} - {dam}" + (f" / {damsire}" if damsire else "")
    if sire or dam:
        return sire or dam
    return ""

def _clean_form_value(value: Any) -> str:
    """Son 6 alanındaki sayısal işaret artefaktını temizler; yarış sembollerini korur."""
    text = normalize_text(value)
    if not text:
        return ""
    # TJK SON6 alanı bazen 6 haneli form dizisinin önüne eksi işareti koyuyor.
    if re.fullmatch(r"-\s*\d{1,6}", text):
        text = text.lstrip("-").strip()
    return text


def _json_rows(payload: Any) -> List[Any]:
    """TJK günlük index yanıtındaki hipodrom kayıtlarını toleranslı çıkarır."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        wanted = {"data", "hipodromlar", "hippodromes", "venues", "program", "kosular", "race"}
        for key, value in payload.items():
            if _key_norm(key) in wanted:
                if isinstance(value, list):
                    return value
                if isinstance(value, dict):
                    vals = list(value.values())
                    if vals and all(isinstance(x, dict) for x in vals):
                        return vals
    return []


def _venue_city_from_record(item: Dict[str, Any]) -> str:
    """AD şehir/hipodrom adıdır; YER bazı kayıtlarda pist konumudur."""
    for field in ("AD", "SEHIR", "SEHIRADI", "HIPODROM", "HIPODROMADI", "YER", "IL", "CITY", "NAME"):
        value = _first_anycase(item, field, default="")
        city = _canonical_city_name(value)
        if city in CITY_IDS:
            return city
    for field in ("AD", "YER", "NAME", "HIPODROMADI"):
        value = normalize_text(_first_anycase(item, field, default=""))
        if value:
            folded = _key_norm(value)
            for known in CITY_IDS:
                if _key_norm(known) in folded:
                    return known
    return ""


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
    try:
        payload = response.json()
    except ValueError as exc:
        preview = normalize_text(response.text[:240])
        raise RuntimeError(f"TJK günlük liste JSON değil (HTTP {response.status_code}). Yanıt: {preview}") from exc

    rows = _json_rows(payload)
    venues: List[str] = []
    venue_keys: Dict[str, str] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        city = _venue_city_from_record(item)
        key = normalize_text(_first_anycase(item, "KEY", "VENUEKEY", "HIPODROMKEY", default=""))
        if city and key:
            if city not in venues:
                venues.append(city)
            venue_keys[city] = key

    if not venues:
        sample = rows[0] if rows and isinstance(rows[0], dict) else payload
        fields = ", ".join(str(k) for k in sample.keys()) if isinstance(sample, dict) else type(payload).__name__
        raise RuntimeError(f"TJK {iso} günlük listesi geldi (HTTP {response.status_code}) fakat hipodrom adı/KEY eşleştirilemedi. Alanlar: {fields or 'boş'}")

    with _CACHE_LOCK:
        _DISCOVERY_CACHE[iso] = (_time.time(), venues)
        # Anahtarları tarih+şehir bazında sakla; tarih değişince eski KEY kullanılmaz.
        for city, key in venue_keys.items():
            _DISCOVERY_CACHE[(iso, city)] = (_time.time(), key)
    return venues


def _map_tjk_json_horse(horse: Dict[str, Any]) -> Dict[str, Any]:
    h = dict(horse)
    # TJK günlük JSON alanları farklı sürümlerde farklı büyük/küçük harfle gelebilir.
    # At kimliği için program numarası kesinlikle kullanılmaz.
    at_id = _first_anycase(
        h, "ATID", "AT_ID", "TJKATID", "TJK_AT_ID", "ATKOD", "ATKODU", "AT_KODU",
        "HORSEID", "HORSE_ID", "HORSEKEY", "HORSE_KEY", "KOD", "ID", default=""
    )
    if not at_id:
        # Bazı TJK cevaplarında kimlik at/horse/data alt nesnesinde bulunabiliyor.
        for nested_key in ("AT", "at", "HORSE", "horse", "DATA", "data"):
            nested = h.get(nested_key)
            if isinstance(nested, dict):
                at_id = _first_anycase(
                    nested, "ATID", "AT_ID", "TJKATID", "ATKOD", "ATKODU",
                    "HORSEID", "HORSE_ID", "ID", default=""
                )
                if at_id:
                    break
    h["atId"] = str(at_id) if at_id not in (None, "") else ""
    h["name"] = _first_anycase(h, "AD", "ATADI", "AT_ADI", "AtAdi", "NAME", "HORSE", "HORSE_NAME", default="")
    h["no"] = _first_anycase(h, "NO", "S", "NUMARA", "NUMBER", "HORSE_NO", default="")
    h["age"] = _first_anycase(h, "YAS", "YAŞ", "AGE", default="")
    h["weight"] = _first_anycase(h, "KILO", "SIKLET", "SİKLET", "WEIGHT", default="")
    h["extraWeight"] = _first_anycase(
        h, "FAZLAKILO", "FAZLA_KILO", "FAZLA KG", "FAZLAKG",
        "FAZLASIKLET", "FAZLA_SIKLET", "EXTRAWEIGHT", "EXTRA_WEIGHT",
        "EXTRAKG", "EXTRA_KG", "ADDITIONALWEIGHT", "OVERWEIGHT",
        "KILOFARKI", "KILO_FARKI", default=""
    )
    h["jockey"] = _first_anycase(h, "JOKEYADI", "JOKEY", "JOKEY_ADI", "JOCKEY", default="")
    h["trainer"] = _first_anycase(h, "ANTRENORADI", "ANTRENOR", "ANT", "TRAINER", default="")
    h["owner"] = _first_anycase(h, "SAHIPADI", "SAHIP", "SAHİP", "OWNER", default="")
    h["hp"] = _first_anycase(h, "HP", "HANDIKAP", "HANDIKAPPUANI", "RATING", default="")

    # TJK ekranında gösterilen SON 6 Y. alanı SON6Y'dir. SON6 bazı JSON
    # sürümlerinde işaretli/yardımcı bir değer içerdiğinden öncelik SON6Y'de.
    form_value = _first_anycase(h, "SON6Y", "SON_ALTI_Y", "SONALTIY", "LAST6", "LASTSIX", "SON6", "SON_ALTI", default="")
    h["last6"] = _clean_form_value(form_value)
    h["form"] = _clean_form_value(_first_anycase(h, "FORMA", "FORM", default=h["last6"])) or h["last6"]

    # AGF: kullanıcının çalışan fetch yapısındaki yöntem aynen uygulanır.
    # Önce AGF1, bulunamazsa AGF alanı TJK program JSON kaydından okunur.
    h["agf"] = _first_anycase(h, "AGF1", "AGF", default="")
    h["odds"] = _first_anycase(h, "GANYAN", "GNY", "ODDS", default="")
    h["st"] = _first_anycase(h, "START", "ST", "KULVAR", default="")
    h["kgs"] = _first_anycase(h, "KGS", default="")
    h["s20"] = _first_anycase(h, "S20", "SON20", default="")
    h["bestTime"] = _first_anycase(h, "EID", "EİD", "ENIYIDERECE", "BESTTIME", default="")

    # Orijin: tam metin varsa aynen kullan; ayrı baba/anne/anne-babası alanları
    # varsa TJK'nın Baba - Anne / Anne Babası biçiminde birleştir.
    origin = _join_origin_fields(h)
    if origin:
        h["origin"] = origin
        h["orijin"] = origin
        h["baba_anne"] = origin
    h["sire"] = _first_anycase(h, "BABAADI", "BABA_ADI", "BABA", "SIRE", default="")
    h["dam"] = _first_anycase(h, "ANNEADI", "ANNE_ADI", "ANNE", "DAM", default="")
    h["dam_sire"] = _first_anycase(h, "ANNEBABASI", "ANNE_BABASI", "ANNEBABASIADI", "DAMSIRE", default="")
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



_AGF_CACHE: Dict[Any, Any] = {}
_AGF_CACHE_TTL = 120

def _get_tjk_auth_key() -> str:
    """TJK resmi veri servisinin X-Auth anahtarını ortam/Streamlit secrets'tan al."""
    key = str(os.getenv("TJK_AUTH_KEY", "") or "").strip()
    if key:
        return key
    try:
        import streamlit as _st
        key = str(_st.secrets.get("TJK_AUTH_KEY", "") or "").strip()
    except Exception:
        key = ""
    return key


def fetch_tjk_agf(date_value: Any, city: str, race_no: Any, timeout: int = 15) -> Dict[str, Any]:
    """TJK resmi AGF servisini çağırıp koşudaki atların gerçek AGF yüzdelerini döndürür.

    TJK servisinin X-Auth anahtarı Streamlit secrets veya TJK_AUTH_KEY ortam
    değişkeninden alınır. Program JSON'undaki AGF1/AGF alanları boşsa bu servis
    ana kaynak olarak kullanılır.
    """
    iso = normalize_date(date_value)
    city = _canonical_city_name(city)
    try:
        race_no_int = int(str(race_no).strip())
    except (TypeError, ValueError):
        return {}

    cache_key = (iso, city, race_no_int)
    with _CACHE_LOCK:
        cached = _AGF_CACHE.get(cache_key)
        if cached and _time.time() - cached[0] < _AGF_CACHE_TTL:
            return dict(cached[1])

    auth_key = _get_tjk_auth_key()
    if not auth_key:
        return {}

    with _CACHE_LOCK:
        venue_entry = _DISCOVERY_CACHE.get((iso, city))
    if not venue_entry:
        _discover_tjk_venues(iso, timeout=min(timeout, 10))
        with _CACHE_LOCK:
            venue_entry = _DISCOVERY_CACHE.get((iso, city))
    venue_key = venue_entry[1] if venue_entry else ""
    if not venue_key:
        return {}

    url = "https://vhs.tjk.org/vss/data/agf"
    response = _tjk_get(
        url,
        timeout=timeout,
        params={"date": iso, "hipodromkey": venue_key, "no": race_no_int},
        headers={"X-Auth": auth_key, "Accept": "application/json"},
    )
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("success"):
        return {}

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    races = data.get("yarislar", []) if isinstance(data, dict) else []
    result: Dict[str, Any] = {}

    def _iter_dicts(value):
        if isinstance(value, dict):
            yield value
            for child in value.values():
                if isinstance(child, (dict, list)):
                    yield from _iter_dicts(child)
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, (dict, list)):
                    yield from _iter_dicts(child)

    for race in races if isinstance(races, list) else []:
        if not isinstance(race, dict):
            continue
        try:
            returned_no = int(str(_first_anycase(race, "NO", "KOSUNO", "KOSU_NO", default="")).strip())
        except (TypeError, ValueError):
            returned_no = race_no_int
        if returned_no != race_no_int:
            continue

        # AGF servisinin bahis/kosu alt ağacındaki at nesnelerini tara.
        for horse in _iter_dicts(race):
            raw_rate = _first_anycase(horse, "AGFORAN", "AGFORANI", "AGF1", "AGF_ORANI", default="")
            if raw_rate in (None, "", "-", "—"):
                continue
            rate_text = str(raw_rate).strip().replace(",", ".")
            match = re.search(r"[0-9]+(?:\.[0-9]+)?", rate_text)
            if not match:
                continue
            try:
                rate = float(match.group(0))
            except ValueError:
                continue
            if not (0 <= rate <= 100):
                continue
            item = {
                "rate": rate,
                "rank": _first_anycase(horse, "AGFSIRANO", "AGF_SIRA", default=""),
                "name": normalize_text(_first_anycase(horse, "AD", "ATADI", "AT_ADI", "NAME", default="")),
                "no": normalize_text(_first_anycase(horse, "NO", "NUMARA", "ATNO", "HORSE_NO", default="")),
            }
            if item["no"]:
                result[f"no:{item['no']}"] = item
            if item["name"]:
                result[f"name:{normalize_text(item['name']).casefold()}"] = item
        if result:
            break

    with _CACHE_LOCK:
        _AGF_CACHE[cache_key] = (_time.time(), result)
    return result

def fetch_worker(date_value: Any, city: str, timeout: int = 45) -> Dict[str, Any]:
    """Eski app.py çağrılarıyla uyumluluk; bağlantı doğrudan TJK'ya yapılır."""
    return fetch_tjk(date_value, city, timeout)


def get_program(date_value: Any, city: str) -> Dict[str, Any]:
    iso_date = normalize_date(date_value)
    city = _canonical_city_name(city)
    data = fetch_tjk(iso_date, city)
    races = data.get("races", [])

    # AGF ayrı TJK servisi üzerinden gelir; yalnızca normalize edilmiş at kaydına
    # değil, programdaki gerçek at nesnesine eklenir. Böylece app.py'nin mevcut
    # AGF sütunu aynı veri akışından değeri okuyabilir. Diğer alanlara dokunulmaz.
    agf_service_races = 0
    agf_service_horses = 0
    agf_service_error = ""
    if _get_tjk_auth_key():
        for race in races:
            if not isinstance(race, dict):
                continue
            race_no = race.get("no") or race.get("NO") or race.get("race_number")
            if not race_no:
                continue
            try:
                agf_map = fetch_tjk_agf(iso_date, city, race_no)
                if not agf_map:
                    continue
                agf_service_races += 1
                for horse in race.get("horses", []) if isinstance(race.get("horses"), list) else []:
                    if not isinstance(horse, dict):
                        continue
                    horse_no = normalize_text(_first_anycase(horse, "no", "NO", "S", "NUMARA", default=""))
                    horse_name = normalize_text(_first_anycase(horse, "name", "AD", "ATADI", "AT_ADI", default=""))
                    item = agf_map.get(f"no:{horse_no}") if horse_no else None
                    if item is None and horse_name:
                        item = agf_map.get(f"name:{horse_name.casefold()}")
                    if item and item.get("rate") is not None:
                        # AGF yüzde alanı kanonik küçük harfli alana yazılır.
                        horse["agf"] = item["rate"]
                        horse["AGFORAN"] = item["rate"]
                        horse["agfRank"] = item.get("rank", "")
                        agf_service_horses += 1
            except Exception as exc:
                agf_service_error = str(exc)[:240]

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
            "agf_service_races": agf_service_races,
            "agf_service_horses": agf_service_horses,
            "agf_service_auth_configured": bool(_get_tjk_auth_key()),
            "agf_service_error": agf_service_error,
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

    # Çalışan fetch ile aynı AGF normalizasyonu.
    result["agf"] = result.get("agf") or result.get("AGF") or ""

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

    origin = result.get("origin") or result.get("orijin") or result.get("Orijin") or result.get("pedigree") or result.get("baba_anne") or _join_origin_fields(result)
    if origin:
        result["origin"] = normalize_text(origin)
        result["orijin"] = normalize_text(origin)
        result["baba_anne"] = normalize_text(origin)

    # Form alanında SON6Y, SON6 yardımcı alanından önce gelir.
    normalized_form = _clean_form_value(
        result.get("form") or result.get("Forma") or result.get("SON6Y")
        or result.get("son6y") or result.get("last6") or result.get("SON6") or ""
    )
    if normalized_form:
        result["form"] = normalized_form
        result["last6"] = normalized_form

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
    """Yalnızca seçilen tarihin TJK JSON listesinde bulunan hipodromları döndürür.

    Bağlantı/JSON/şema hataları çağırana aktarılır; arayüz gerçek hatayı gösterebilir.
    Boş liste yalnızca TJK'nın gerçekten boş liste döndürmesidir.
    """
    return _discover_tjk_venues(date_value)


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
    "raceNo": ["raceNo", "kosuNo", "KosuNo", "K. No", "No"],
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
        # TJK AtKosuBilgileri güncel HTML sırası:
        # Tarih, Şehir, Msf, Pist, S (bitiriş), Derece, Sıklet, Takı,
        # Jokey, St, Gny, Grup, K. No, K. Adı, Ant., Sahip,
        # HP, İkramiye, S20, Video, Foto. K. No ve K. Adı ayrı TD'dir.
        cols = [
            "date", "city", "distance", "surface", "place", "time",
            "weight", "equipment", "jockey", "post", "odds", "group",
            "raceNo", "raceName", "trainer", "owner", "hp", "prize",
            "l20", "video", "photo",
        ]
        vals = list(row)
        if len(vals) < 6:
            return None
        out = {cols[i]: _clean_value(vals[i]) for i in range(min(len(vals), len(cols)))}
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
    # TJK'nın herkese açık at geçmişi sayfası; VHS/X-Auth gerektirmez.
    # Bu URL, kullanıcının paylaştığı TJK istatistik sayfasındaki
    # "Hipodrom / Jokey / Pist / Mesafe" bağlantılarının kullandığı
    # gerçek büyük-küçük harf ve parametre adlarıyla aynıdır.
    # TJK sayfası QueryParameter_YIL=-1 ile tüm yılları döndürür.
    from urllib.parse import urlencode
    query = urlencode({"QueryParameter_AtId": str(at_id), "QueryParameter_YIL": "-1"})
    urls = [
        f"{TJK_BASE}/TR/YarisSever/Query/ConnectedPage/AtKosuBilgileri?{query}",
        # Bazı eski TJK sayfaları 1=1 parametresini de kullanır.
        f"{TJK_BASE}/TR/YarisSever/Query/ConnectedPage/AtKosuBilgileri?1=1&{query}",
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
        "grup": "group", "knokadi": "raceName", "knokko": "raceName",
        "kadi": "raceName", "kcins": "raceType", "ant": "trainer",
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
                    "Referer": f"{TJK_BASE}/TR/YarisSever/Query/Page/AtKosuIstatistikleri?Atkodu={at_id}",
                    "Cache-Control": "no-cache",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-origin",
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
                # TJK'nın gerçek tbody satırında K. No ve K. Adı iki ayrı
                # hücredir; thead başlığı ise bunları tek başlıkta birleştirir.
                # Bu nedenle 19+ hücreli satırlarda başlık indekslerini değil,
                # TJK'nın gözlenen 21 hücrelik satır sırasını kullan.
                if len(texts) >= 19:
                    cols = [
                        "date", "city", "distance", "surface", "place", "time", "weight",
                        "equipment", "jockey", "post", "odds", "group", "raceNo", "raceName",
                        "trainer", "owner", "hp", "prize", "l20", "video", "photo",
                    ]
                    row = {cols[i]: texts[i] for i in range(min(len(cols), len(texts)))}
                elif header_map:
                    for ci, key in header_map.items():
                        if ci < len(texts):
                            row[key] = texts[ci]

                nr = _normalize_history_row(row)
                if nr and nr.get("date"):
                    parsed.append(nr)

            if parsed:
                # TJK sayfası sonuç sayısını HTML içinde ayrıca bildiriyor.
                # Bu sayı ayrıştırılan satırdan fazlaysa eksik geçmişi tam veri
                # gibi döndürme; analiz motoru eksik veriyle çalışmasın.
                count_match = re.search(
                    r"Toplam\s+(\d+)\s+sonu[cç]tan\s+(\d+)\s+tanesi\s+g[oö]steriliyor",
                    response.text or "", re.IGNORECASE,
                )
                if count_match:
                    total_count = int(count_match.group(1))
                    shown_count = int(count_match.group(2))
                    # TJK bazı atlarda ilk sayfayı gösterip kalan kayıtları
                    # sayfalama/AJAX ile yükler. Önceki kod toplam > gösterilen
                    # olduğunda ayrıştırılmış satırların tamamını çöpe atıyordu;
                    # bu yüzden bu atların geçmişi sıfır görünüyordu. Mevcut
                    # gerçek satırları koru ve eksik olma durumunu metadata ile
                    # bildir. Böylece veri kaybolmaz ve eksiklik gizlenmez.
                    parsed_count = len(parsed)
                    for item in parsed:
                        item["_pageShownCount"] = shown_count
                        item["_totalHistoryCount"] = total_count
                        item["_historyPartial"] = bool(
                            shown_count < total_count or parsed_count < shown_count
                        )
                    if parsed_count < shown_count:
                        last_error = RuntimeError(
                            f"TJK {shown_count} kayıt gösterdi; {parsed_count} satır ayrıştırıldı."
                        )
                return parsed
            last_error = RuntimeError("TJK geçmiş tablosu bulundu ancak yarış satırı ayrıştırılamadı")
        except Exception as exc:
            last_error = exc

    if last_error:
        raise last_error
    return []


def get_horse_history(at_id: Any, timeout: int = 45, force_refresh: bool = False) -> Dict[str, Any]:
    """At geçmişini TJK'dan alır; force_refresh cache'i atlayarak kaynağa gider."""
    if at_id in (None, ""):
        return {"ok": False, "history": [], "historyCount": 0, "error": "atId yok"}
    if not force_refresh:
        cached = _load_at_data_cache("history", at_id)
        if isinstance(cached, dict) and cached.get("ok") and isinstance(cached.get("history"), list):
            return cached
    try:
        history = _direct_tjk_history(str(at_id), timeout=min(timeout, 35))
        if not history:
            return {
                "ok": False, "history": [], "historyCount": 0,
                "error": "TJK AtKosuBilgileri sayfası açıldı ancak geçmiş koşu satırı bulunamadı.",
                "historySource": "TJK AtKosuBilgileri (açık sayfa)", "atId": str(at_id),
            }
        partial_rows = [r for r in history if isinstance(r, dict) and r.get("_historyPartial")]
        result = {
            "ok": True, "history": history, "historyCount": len(history),
            "historyComplete": not bool(partial_rows),
            "historyReportedTotal": max(
                [int(r.get("_totalHistoryCount", len(history)) or len(history)) for r in partial_rows]
                or [len(history)]
            ),
            "earnings": _earnings_from_history(history),
            "historySource": "TJK AtKosuBilgileri (açık sayfa)",
            "atId": str(at_id),
        }
        _save_at_data_cache("history", at_id, result)
        return result
    except Exception as exc:
        return {
            "ok": False, "history": [], "historyCount": 0,
            "error": str(exc), "historySource": "TJK AtKosuBilgileri (açık sayfa)",
            "atId": str(at_id),
        }


def get_horse_workouts(horse: str, at_id: Any = None, timeout: int = 45, force_refresh: bool = False) -> Dict[str, Any]:
    """TJK İdman İstatistikleri tablosunu gerçek kolon adlarıyla çözümler.

    Önce TJK at kimliğiyle sorgular (QueryParameter_AtId); kimlik yoksa
    at adıyla arar. TJK tablosunun 19 kolonlu güncel yapısını ortak galop
    alanlarına dönüştürür.
    """
    horse_name = normalize_text(horse)
    if not horse_name and at_id in (None, ""):
        return {"ok": False, "workouts": [], "error": "At adı/AtId yok"}
    if at_id not in (None, "") and not force_refresh:
        cached = _load_at_data_cache("workouts", at_id)
        if isinstance(cached, dict) and cached.get("ok") and isinstance(cached.get("workouts"), list):
            return cached

    from urllib.parse import quote
    urls = []
    if at_id not in (None, ""):
        # Önce gerçek TJK AtId ile sorgula.
        urls.extend([
            f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?QueryParameter_AtId={quote(str(at_id))}",
            f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?1=1&QueryParameter_AtId={quote(str(at_id))}",
        ])
    # AtId yanlış/eskimiş veya TJK sayfasında sonuçsuzsa at adıyla da dene.
    # Bu yedek sorgu yalnızca AtId sorguları sonuç üretmediğinde çalışır.
    if horse_name:
        urls.extend([
            f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?QueryParameter_ATADI={quote(horse_name)}",
            f"{TJK_BASE}/TR/YarisSever/Query/Page/IdmanIstatistikleri?QueryParameter_AtAdi={quote(horse_name)}",
        ])

    def norm_header(value: Any) -> str:
        value = normalize_text(value).lower()
        value = (value.replace("ı", "i").replace("ş", "s").replace("ğ", "g")
                      .replace("ü", "u").replace("ö", "o").replace("ç", "c"))
        return re.sub(r"[^a-z0-9]+", "", value)

    aliases = {
        "atadi": "horse", "irk": "breed", "cins": "sex", "cinsiyet": "sex", "yas": "age",
        "1400m": "m1400", "1200m": "m1200", "1000m": "m1000", "800m": "m800",
        "600m": "m600", "400m": "m400", "200m": "m200",
        "durum": "status", "itarihi": "date", "tarih": "date", "ihip": "city", "ihipodrom": "city",
        "pdur": "track_position", "pist": "surface", "itur": "type", "ituru": "type", "ituruu": "type",
        "ijokeyi": "jockey", "detay": "detail", "1400": "m1400", "1200": "m1200",
        "1000": "m1000", "800": "m800", "600": "m600", "400": "m400", "200": "m200",
    }
    last_error = None
    for url in urls:
        try:
            response = _tjk_get(url, timeout=min(timeout, 30), headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": f"{TJK_BASE}/TR/YarisSever/Query/ConnectedPage/AtKosuBilgileri?QueryParameter_AtId={quote(str(at_id or ''))}",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
            })
            response.raise_for_status()
            rows = _TJKTableParser().feed(response.text or "")
            header_idx = None
            header_map: Dict[int, str] = {}
            for ri, cells in enumerate(rows):
                headers = [norm_header(c[0]) for c in cells]
                has_date = any(h in headers for h in ("itarihi", "tarih"))
                has_distance = any(h in headers for h in ("400m", "600m", "400", "600", "m400", "m600"))
                if has_date and has_distance:
                    header_idx = ri
                    header_map = {i: aliases[h] for i, h in enumerate(headers) if h in aliases}
                    break

            workouts = []
            for ri, cells in enumerate(rows):
                if header_idx is not None and ri <= header_idx:
                    continue
                values = [_clean_value(c[0]) for c in cells]
                if len(values) < 10:
                    continue
                # İdman tarihi TJK'da dd.mm.yyyy biçimindedir.
                date_value = ""
                if header_map and "date" in header_map.values():
                    date_idx = next(i for i, key in header_map.items() if key == "date")
                    if date_idx < len(values):
                        date_value = values[date_idx]
                else:
                    # Güncel TJK tablosunun sabit sırası:
                    # At, Irk, Cins, Yaş, 1400,1200,1000,800,600,400,200,
                    # Durum, İ.Tarihi, İ.Hip., P.Dur, Pist, İ.Türü, İ.Jokeyi, Detay
                    date_value = values[12] if len(values) > 12 else ""
                if not re.search(r"\d{1,2}[./]\d{1,2}[./]20\d{2}", str(date_value)):
                    continue

                row: Dict[str, Any] = {"values": values, "raw": values, "date": date_value}
                if header_map:
                    for ci, key in header_map.items():
                        if ci < len(values):
                            row[key] = values[ci]
                keys = ["horse", "breed", "sex", "age", "m1400", "m1200", "m1000", "m800",
                        "m600", "m400", "m200", "status", "date", "city", "track_position",
                        "surface", "type", "jockey", "detail"]
                if not header_map or not any(row.get(k) for k in ("m1400", "m1200", "m1000", "m800", "m600", "m400", "m200")):
                    row.update({key: values[i] for i, key in enumerate(keys) if i < len(values) and key not in row})

                # TJK bazen boş süre alanlarını boş string döndürür; sadece gerçek
                # süre bulunan idmanları kabul et, 400m sprint tek başına da geçerlidir.
                if any(str(row.get(k) or "").strip() for k in
                        ("m1400", "m1200", "m1000", "m800", "m600", "m400", "m200")):
                    workouts.append(row)

            if workouts:
                # TJK tarih biçimini sıralanabilir hale getir; en yeni galop ilk sırada.
                def workout_date_key(item):
                    try:
                        return datetime.strptime(str(item.get("date", ""))[:10], "%d.%m.%Y")
                    except Exception:
                        return datetime.min
                workouts.sort(key=workout_date_key, reverse=True)
                result = {"ok": True, "workouts": workouts, "workoutCount": len(workouts),
                          "workoutSource": "TJK IdmanIstatistikleri (AtId ile doğrudan)",
                          "atId": str(at_id) if at_id not in (None, "") else ""}
                if at_id not in (None, ""):
                    _save_at_data_cache("workouts", at_id, result)
                return result
            last_error = RuntimeError("TJK idman sayfası açıldı ancak tarihli ve dereceli galop satırı ayrıştırılamadı.")
        except Exception as exc:
            last_error = exc
    return {"ok": False, "workouts": [], "error": str(last_error or "TJK galop verisi bulunamadı.")}


def get_horse_enrichment(
    at_id: Any, horse: str, timeout: int = 30, target_date: Any = None,
    target_city: str = "", target_distance: Any = None, target_surface: str = "",
    target_class: str = "", force_refresh: bool = False,
) -> Dict[str, Any]:
    """At geçmişi ve galoplarını doğrudan TJK'dan, seri ve ortak limit kontrolüyle alır."""
    # Aynı at için iki eşzamanlı TJK isteği üretme; 429 riskini azalt.
    history_data = get_horse_history(at_id, timeout=timeout, force_refresh=force_refresh)
    # Geçmiş ve galop kaynakları birbirinden bağımsız olarak doğrudan sorgulanır.
    workout_data = get_horse_workouts(horse, at_id=at_id, timeout=timeout, force_refresh=force_refresh)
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
        "workoutSource": workout_data.get("workoutSource", ""),
        "horseDetail": history_data.get("horseDetail", {}),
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
