"""BİZİM SKOR V2 — 5 bileşenli, ağırlıklı ve 500 puanlık kural motoru.

Ham bileşenlerin her biri 0-100 aralığındadır. Toplam katkı ağırlıkları:
- Koşu Şartı Uyumu: %20 (100 puan)
- Pist / Mesafe: %25 (125 puan)
- Pist Performansı: %20 (100 puan)
- Güncel Form: %30 (150 puan)
- Start / Kulvar: %5 (25 puan)

Öğrenme ve AUC yoktur; disk arşivi veya ekran görüntüsü mekanizması yoktur.
Atın yalnızca 1 geçmiş yarışı olsa bile mevcut verilerle skor hesaplanır.
Eksik veri olan bileşen 0 puan alır; at analizden çıkarılmaz.
Girdi sözlükleri DEĞİŞTİRİLMEZ (cache güvenliği için).
"""
from __future__ import annotations
from datetime import date, datetime
import math
import re
from typing import Any, Dict, List


# ------------------------------------------------------------
# Yardımcılar
# ------------------------------------------------------------
def _deep_first(obj, keys, default=None, _depth=0):
    """Alanı önce üst seviyede, bulunamazsa iç içe dict/list yapılarında arar."""
    if _depth > 6:
        return default
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if v not in (None, "", "-", [], {}) and not isinstance(v, (dict, list)):
                return v
        for v in obj.values():
            if isinstance(v, (dict, list)):
                found = _deep_first(v, keys, None, _depth + 1)
                if found not in (None, ""):
                    return found
    elif isinstance(obj, list):
        for v in obj[:20]:
            if isinstance(v, (dict, list)):
                found = _deep_first(v, keys, None, _depth + 1)
                if found not in (None, ""):
                    return found
    return default


def _first(d, keys, default=None):
    return _deep_first(d, keys, default) if isinstance(d, dict) else default


def _num(v):
    """TJK sayısal alanlarını güvenli biçimde float'a çevirir."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            x = float(v)
            return x if math.isfinite(x) else None
        except Exception:
            return None
    s = str(v).strip()
    if not s or s in {"-", "—", "–", "None", "nan", "NaN"}:
        return None
    # 1.24.77 gibi dereceler sayı değildir.
    if re.fullmatch(r"\d{1,2}\.\d{2}\.\d{2}", s):
        return None
    if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+,\d+", s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        x = float(m.group(0))
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _norm(v):
    return (str(v or "").strip().lower().replace("ı", "i").replace("İ", "i")
            .replace("ş", "s").replace("ğ", "g").replace("ü", "u")
            .replace("ö", "o").replace("ç", "c"))


def _surface(r):
    s = _norm(_first(r, ["surface", "pist", "Pist", "Surface", "trackSurface",
                         "surfaceType", "track", "zemin"], ""))
    if s.startswith(("k:", "k-")) or s == "k" or any(x in s for x in ("kum", "dirt", "sand")):
        return "kum"
    if s.startswith(("c:", "c-", "cim:")) or s in ("c", "cim") or any(x in s for x in ("cim", "grass", "turf")):
        return "cim"
    if s.startswith(("s:", "s-")) or s == "s" or any(x in s for x in ("sentetik", "synthetic", "polytrack", "fiber")):
        return "sentetik"
    return s


_TR_MONTHS = {
    "oca": 1, "sub": 2, "mar": 3, "nis": 4, "may": 5, "haz": 6,
    "tem": 7, "agu": 8, "eyl": 9, "eki": 10, "kas": 11, "ara": 12,
}


def _dt(v):
    """Tarihi geniş biçim desteğiyle çözer; çözülemezse None."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    if not s:
        return None
    for f in ("%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(s[:10], f).date()
        except Exception:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except Exception:
        pass
    m = re.search(r"(\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{4}[./-]\d{1,2}[./-]\d{1,2})", s)
    if m:
        tok = m.group(1)
        for f in ("%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                return datetime.strptime(tok, f).date()
            except Exception:
                pass
    # "07 Eki 2026" / "7 Ekim 2026"
    m = re.search(r"(\d{1,2})\s+([A-Za-zÇĞİÖŞÜçğıöşü]{3,})\.?\s+(\d{4})", s)
    if m:
        mon = _TR_MONTHS.get(_norm(m.group(2))[:3])
        if mon:
            try:
                return date(int(m.group(3)), mon, int(m.group(1)))
            except Exception:
                pass
    return None


def _row_date(r):
    return _dt(_first(r, ["date", "tarih", "Tarih", "raceDate", "race_date",
                          "kosuTarihi", "runDate", "run_date"], None))


def _place(r):
    x = _num(_first(r, ["place", "sira", "Sıra", "S", "finish", "finishPosition", "rank"], None))
    return x if x is not None and x > 0 else None


def _dist(r):
    return _num(_first(r, ["distance", "msf", "mesafe", "Msf"], None))


_GATE_KEYS = [
    "gate", "gateNo", "gate_no", "draw", "drawNo", "draw_no",
    "stall", "stallNo", "stall_no", "barrier", "barrierNo",
    "startNumber", "start_number", "startingGate", "starting_gate",
    "kulvar", "Kulvar", "kulvarNo", "kulvar_no", "startGate",
    "start_gate", "box", "boxNo"
]


def _gate(r):
    """Geçmiş yarış kaydındaki kulvarı iç içe alanlarda da arar."""
    return _num(_first(r, _GATE_KEYS, None))


def _direct_gate(r):
    """Bugünkü at kulvarını yalnızca doğrudan kayıttan okur; geçmişe düşmez."""
    if not isinstance(r, dict):
        return None
    for key in _GATE_KEYS:
        value = r.get(key)
        if value not in (None, "", "-") and not isinstance(value, (dict, list)):
            parsed = _num(value)
            if parsed is not None:
                return parsed
    return None


def _class(r):
    keys = ["className", "class", "sinif", "Sınıf", "raceName", "race_name",
            "kosu", "Koşu", "condition", "raceType", "raceCondition"]
    parts = []
    if isinstance(r, dict):
        for k in keys:
            v = r.get(k)
            if v not in (None, "", "-") and not isinstance(v, (dict, list)):
                parts.append(str(v))
    if not parts:
        v = _first(r, keys, "")
        parts = [str(v)] if v else []
    return " | ".join(parts)


def _history(h):
    rows = h.get("_history", []) if isinstance(h, dict) else []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _mean(xs):
    clean = []
    for x in xs:
        try:
            y = float(x)
            if math.isfinite(y):
                clean.append(y)
        except Exception:
            continue
    return sum(clean) / len(clean) if clean else None


def _stats(rows):
    p = [_place(r) for r in rows]
    p = [x for x in p if x is not None]
    if not p:
        return None
    return {"sample": len(p), "wins": sum(x == 1 for x in p),
            "top3": sum(x <= 3 for x in p), "top5": sum(x <= 5 for x in p),
            "avg": _mean(p)}


_RATE_PRIOR = 0.30   # örneklem azken çekilecek nötr başarı oranı
_RATE_PRIOR_N = 3.0  # prior'ın "sanal örneklem" ağırlığı


def _rate_score(rows):
    """Top-3 oranı + ortalama sıra; küçük örneklem nötr değere doğru çekilir."""
    st = _stats(rows)
    if not st:
        return None
    n = st["sample"]
    avg_score = max(0.0, min(1.0, 1 - (st["avg"] - 1) / max(8.0, n ** 0.15 * 8)))
    raw = max(0.0, min(1.0, 0.65 * (st["top3"] / n) + 0.35 * avg_score))
    return (raw * n + _RATE_PRIOR * _RATE_PRIOR_N) / (n + _RATE_PRIOR_N)


# ------------------------------------------------------------
# Sınıf tablosu (app.py ile PAYLAŞILIR)
# ------------------------------------------------------------
CLASS_BASE = {
    "G1": 100, "A1": 95, "G2": 90, "A2": 90, "G3": 80, "A3": 80,
    "H24": 90, "H23": 85, "H22": 80, "H21": 70, "H20": 75,
    "H19": 70, "H18": 65, "H17": 60, "H16": 50, "H15": 40,
    "H14": 30, "H13": 20,
    "KV24": 90, "KV18": 80, "KV9": 70, "KV8": 70, "KV7": 60, "KV6": 60,
    "S27": 15, "S19": 25, "S5": 50, "S4": 40, "S3": 30, "S2": 20, "S1": 10,
    "MAIDEN": 10, "AÇIK": 90,
}

# Birincilik ve ikincilik ayrımını koruyan, geride kalan sıraları daha
# belirgin ayıran bitiriş katsayıları. İlk 5'e girmenin değeri korunur;
# 6. ve sonrası kademeli olarak daha düşük katkı verir.
FINISH_FACTOR = {
    1: 1.00, 2: 0.88, 3: 0.77, 4: 0.67, 5: 0.58,
    6: 0.49, 7: 0.41, 8: 0.34, 9: 0.28, 10: 0.23,
    11: 0.19, 12: 0.16, 13: 0.13, 14: 0.11, 15: 0.09,
    16: 0.07, 17: 0.05, 18: 0.03,
}


def normalize_race_group(value):
    s = _norm(value)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    m = re.search(r"(?<![a-z0-9])(?:g|grup|group)\s*[- ]?([123])(?![0-9])", s)
    if m:
        return f"G{m.group(1)}"
    m = re.search(r"(?<![a-z0-9])(?:acik|a)\s*[- ]?([123])(?![0-9])", s)
    if m:
        return f"A{m.group(1)}"
    m = re.search(r"(?<![a-z0-9])kv\s*[- ]?(\d+)", s)
    if m:
        return f"KV{m.group(1)}"
    m = re.search(r"(?<![a-z0-9])(?:h|handikap)\s*[- ]?(\d+)", s)
    if m:
        return f"H{m.group(1)}"
    # "S" tek harf olarak yalnızca bitişik rakamla ("S3") veya Şartlı sözcüğüyle.
    m = re.search(r"(?:sartli|sart)\s*[- /]?(\d+)", s) or re.search(r"(?<![a-z0-9])s(\d+)(?![a-z0-9])", s)
    if m:
        return f"S{m.group(1)}"
    if "maiden" in s:
        return "MAIDEN"
    if re.search(r"(?<![a-z0-9])acik(?![a-z0-9])", s):
        return "AÇIK"
    return ""


def _class_fallback(group):
    """Tabloda olmayan numaralar için aynı mantıkla ara değer üretir."""
    m = re.fullmatch(r"(H|KV|S)(\d+)", group or "")
    if not m:
        return 0.0
    fam, n = m.group(1), int(m.group(2))
    if fam == "H":
        if n <= 12:
            return 10.0
        if n <= 16:
            return 20.0 + (n - 13) * 10.0
        return min(90.0, 50.0 + (n - 16) * 5.0)
    if fam == "KV":
        return max(40.0, min(90.0, 35.0 + n * 2.5))
    # Şartlı
    if n <= 5:
        return n * 10.0
    return 20.0


def class_base_points(value):
    g = normalize_race_group(value)
    if not g:
        return 0.0
    if g in CLASS_BASE:
        return float(CLASS_BASE[g])
    return float(_class_fallback(g))


def finish_factor(place):
    p = _num(place)
    if p is None or p <= 0:
        return None
    p = int(p)
    if p in FINISH_FACTOR:
        return FINISH_FACTOR[p]
    # 18. sıra ve sonrası için katsayı taban seviyede tutulur.
    return 0.10 if p > 18 else None


# ------------------------------------------------------------
# Bileşenler
# ------------------------------------------------------------
def _condition_group_scores(prior):
    """Her geçmiş koşunun sınıf taban puanını bitiriş katsayısıyla çarpar.

    Aynı koşu grubundaki yarışların ortalaması alınmaz; tüm geçerli geçmiş
    yarışların katkıları toplanır. Hedef tarih filtresi _current_values içinde
    uygulanır.
    """
    groups = {}
    for r in prior:
        group = normalize_race_group(_class(r))
        base = class_base_points(group)
        ff = finish_factor(_place(r))
        if not group or base <= 0 or ff is None:
            continue
        groups.setdefault(group, []).append(base * ff)
    return {g: sum(v) for g, v in groups.items() if v}


def calculate_condition_score(prior, today_condition=""):
    """Geçmiş sınıf performansını ve bugünkü koşunun sınıf taban puanını birleştirir.

    Bugünkü yarış henüz koşulmadığı için bitiriş katsayısı uygulanmaz; bugünkü
    koşunun sınıf taban puanı bir değerlendirme girdisi olarak eklenir.
    Geçmiş yarışlarda sınıf taban puanı x bitiriş katsayısı kullanılır.
    Bileşen 0-100 aralığında tutulur.
    """
    values = []
    groups = {}
    for r in prior:
        group = normalize_race_group(_class(r))
        base = class_base_points(group)
        ff = finish_factor(_place(r))
        if not group or base <= 0 or ff is None:
            continue
        value = base * ff
        values.append(value)
        groups.setdefault(group, []).append(value)

    # Bugünkü koşunun sınıfı da puanlamaya dahil edilir.
    today_group = normalize_race_group(today_condition)
    today_base = class_base_points(today_condition)
    if today_group and today_base > 0:
        values.append(today_base)
        groups.setdefault(today_group, []).append(today_base)

    score = (sum(values) / len(values)) if values else 0.0
    group_means = {g: sum(v) / len(v) for g, v in groups.items() if v}
    return max(0.0, min(100.0, score)), group_means


def _distance_coeff(diff):
    """Sürekli mesafe katsayısı (1450 vs 1400 gibi 100'ün katı olmayan farklar dahil)."""
    if diff <= 0:
        return 1.00
    if diff <= 100:
        return .95
    if diff <= 200:
        return .90
    if diff <= 300:
        return .85
    if diff <= 400:
        return .80
    return None


def _recency_weight(row, target_date=None, half_life_days=150.0):
    """Yakın tarihli yarışlara daha fazla ağırlık verir; tarih yoksa nötr kalır."""
    rd = _row_date(row)
    td = _dt(target_date) if target_date is not None else None
    if rd is None or td is None:
        return 1.0
    age = max(0, (td - rd).days)
    return max(0.20, 2.0 ** (-age / max(1.0, half_life_days)))


def _weighted_finish_rate(rows, target_date=None, distance_target=None,
                          surface_target=None, max_distance=500.0,
                          distance_decay=300.0, prior_strength=1.0):
    """Bitiriş katsayısını tarih/mesafe uyumuyla ağırlıklandırıp küçük örneklemi dengeler."""
    weighted_sum = 0.0
    weight_sum = 0.0
    for row in rows:
        place = _place(row)
        ff = finish_factor(place)
        if ff is None:
            continue
        if surface_target and _surface(row) != surface_target:
            continue

        distance_weight = 1.0
        if distance_target is not None:
            rd = _dist(row)
            if rd is None:
                continue
            diff = abs(rd - distance_target)
            if diff > max_distance:
                continue
            distance_weight = 1.0 / (1.0 + diff / max(1.0, distance_decay))

        weight = _recency_weight(row, target_date) * distance_weight
        weighted_sum += ff * weight
        weight_sum += weight

    # 0.30 nötr öncül; az sayıda yarışın puanı aşırı oynatmasını önler.
    prior = 0.35
    if weight_sum <= 0:
        return None
    return (weighted_sum + prior * prior_strength) / (weight_sum + prior_strength)


def score_pist_mesafe(prior, target):
    """Aynı pistte yakın mesafe performansı; güncellik ve mesafe farkı ağırlıklıdır."""
    surf = _surface(target)
    td = _dist(target)
    target_date = target.get("date")
    if not surf or td is None:
        return 0.0
    rate = _weighted_finish_rate(
        prior, target_date=target_date, distance_target=td,
        surface_target=surf, max_distance=400.0,
        distance_decay=220.0, prior_strength=1.5,
    )
    return max(0.0, min(100.0, 100.0 * rate)) if rate is not None else 0.0


def score_pist_performansi(prior, target):
    """Aynı pistteki performans; yakın mesafe ve yakın tarih daha etkili."""
    surf = _surface(target)
    td = _dist(target)
    if not surf:
        return 0.0
    rate = _weighted_finish_rate(
        prior, target_date=target.get("date"), distance_target=td,
        surface_target=surf, max_distance=700.0,
        distance_decay=450.0, prior_strength=2.0,
    )
    return max(0.0, min(100.0, 100.0 * rate)) if rate is not None else 0.0


def score_guncel_form(prior, target_date=None):
    """Son altı yarış; en yeni yarış en yüksek ağırlığı alır, küçük örneklem dengelenir."""
    rows = sorted(prior, key=lambda r: (_row_date(r) or date.min), reverse=True)[:6]
    weights = [1.00, 0.86, 0.74, 0.63, 0.53, 0.44]
    weighted_sum = 0.0
    weight_sum = 0.0
    for recency_rank, (w, row) in enumerate(zip(weights, rows)):
        ff = finish_factor(_place(row))
        if ff is None:
            continue
        rw = _recency_weight(row, target_date)
        weight = w * rw
        weighted_sum += ff * weight
        weight_sum += weight
    if weight_sum <= 0:
        return 0.0
    prior = 0.30
    prior_strength = 1.5
    return max(
        0.0, min(100.0,
        100.0 * (weighted_sum + prior * prior_strength) / (weight_sum + prior_strength))
    )


def _start_finish_points(place):
    """Start/kulvar bileşeninin bitiriş puanı: 1.=30, 2.=25, 3.=20, 4.=15, sonrası=10."""
    p = _place({"place": place})
    if p is None:
        return None
    p = int(p)
    if p == 1:
        return 30.0
    if p == 2:
        return 25.0
    if p == 3:
        return 20.0
    if p == 4:
        return 15.0
    return 10.0


def score_start_kulvar(prior, target, today_gate):
    """Son 6 yarıştan, bugünkü mesafeye göre kulvar uyumunu tahmin eder.

    - Yalnızca hedef tarihten önceki geçmiş yarışlar verilir.
    - Son 6 yarış incelenir; bugünkü mesafenin en fazla 100 m uzağındaki
      yarışlar kullanılır.
    - Mesafe aynıysa tam, 1-50 m farkta %75, 51-100 m farkta %50 ağırlık verilir.
    - Geçmişteki başarılı kulvardan bugünkü kulvar daha dışarıdaysa (daha büyük
      numara), her ek kulvar için 1 temel puan düşülür. Bugünkü kulvar daha
      içeride/eşitse geçmiş bitiriş puanı düşürülmez.
    - Ağırlıklı ortalama 30 puan üzerinden 0-100'e çevrilir.
    """
    td = _dist(target)
    tg = _num(today_gate)
    if td is None or tg is None:
        return 0.0

    rows = sorted(prior, key=lambda r: (_row_date(r) or date.min), reverse=True)[:6]
    weighted_points = []
    weights = []
    for r in rows:
        rd = _dist(r)
        rg = _gate(r)
        place = _place(r)
        base = _start_finish_points(place)
        if rd is None or rg is None or base is None:
            continue
        diff = abs(rd - td)
        if diff > 100:
            continue
        if diff == 0:
            distance_weight = 1.0
        elif diff <= 50:
            distance_weight = 0.75
        else:
            distance_weight = 0.50

        # Dış kulvara doğru geçişte geçmiş kulvar başarısına mesafe farkı kadar
        # temkinli ceza uygulanır. İçeri doğru geçişte ceza uygulanmaz.
        outward_shift = max(0.0, tg - rg)
        adjusted = max(10.0, base - outward_shift)
        weighted_points.append(adjusted * distance_weight)
        weights.append(distance_weight)

    if not weighted_points or not sum(weights):
        return 0.0
    average_points = sum(weighted_points) / sum(weights)
    return max(0.0, min(100.0, (average_points / 30.0) * 100.0))




def _dynamic_weights(horse, race, prior_count):
    """BİZİM SKOR ağırlıkları yalnızca BUGÜNKÜ KOŞU ŞARTINA göre seçilir.

    Yaş bilgisi kesinlikle kullanılmaz. Maiden, Şartlı, Handikap, KV ve
    Grup/Açık koşular birbirinden ayrılır. Ağırlıklar 100 toplamlıdır.
    Az geçmişli atlarda pist/mesafe örneklemi zayıfsa sınırlı aktarım forma yapılır.
    """
    meta = race.get("meta") if isinstance(race.get("meta"), dict) else {}
    condition = (race.get("condition") or race.get("raceName") or
                 race.get("race_name") or meta.get("raw") or meta.get("detail") or "")
    group = normalize_race_group(condition)

    # Her koşu şartı için açık ve ayrı ağırlık profili.
    # Bileşenler: şart uyumu / pist-mesafe / pist performansı / form / kulvar.
    profiles = {
        "MAIDEN": (25, 20, 15, 35, 5),
        "S3":     (20, 25, 15, 35, 5),
        "S4":     (22, 25, 18, 30, 5),
        "S5":     (25, 22, 20, 28, 5),
        "H15":    (20, 25, 20, 30, 5),
        "H16":    (22, 25, 20, 28, 5),
        "H17":    (24, 22, 22, 27, 5),
        "KV7":    (25, 20, 23, 27, 5),
        "KV8":    (27, 18, 25, 25, 5),
        "KV9":    (28, 17, 27, 23, 5),
        "G1":     (30, 15, 28, 20, 5),
        "G2":     (28, 17, 27, 21, 5),
        "G3":     (26, 19, 25, 23, 5),
        "A1":     (28, 17, 27, 23, 5),
        "A2":     (26, 19, 25, 25, 5),
        "A3":     (24, 20, 24, 27, 5),
    }
    if group in profiles:
        vals = profiles[group]
    elif group.startswith("H"):
        vals = (22, 24, 21, 28, 5)
    elif group.startswith("KV"):
        vals = (26, 19, 24, 26, 5)
    elif group.startswith("S"):
        vals = (22, 24, 18, 31, 5)
    elif group.startswith(("G", "A")):
        vals = (27, 18, 26, 24, 5)
    else:
        vals = (22, 24, 20, 29, 5)

    keys = ("kosu_sarti_uyumu", "pist_mesafe", "pist_performansi", "guncel_form", "start_kulvar")
    weights = dict(zip(keys, vals))

    # Az geçmiş: yalnızca atın geçmiş sayısına göre pist/mesafe ağırlığının
    # en fazla 6 puanı forma aktarılır. Koşu şartı profili korunur.
    if prior_count < 3:
        transfer = min(6.0, (3 - prior_count) * 2.0, weights["pist_mesafe"])
        weights["pist_mesafe"] -= transfer
        weights["guncel_form"] += transfer
    total = sum(weights.values()) or 100.0
    return {k: v / total for k, v in weights.items()}

def _condition_relative_score(prior, today_condition, target_date=None):
    """Bugünkü sınıfa göre geçmiş sınıf başarısını ölçer.

    Bugünkü koşu sınıfını her ata aynı sabit puan olarak ekleyip ortalamayı
    yapay biçimde yükseltmez. Eşit/üst sınıfta iyi bitiriş daha değerlidir.
    Veri yoksa nötr 45 döndürülür; sıfırla cezalandırılmaz.
    """
    target_base = class_base_points(today_condition)
    if target_base <= 0:
        return 45.0
    values, weights = [], []
    for row in prior:
        base = class_base_points(_class(row))
        ff = finish_factor(_place(row))
        if base <= 0 or ff is None:
            continue
        # Daha üst sınıfta alınan dereceyi ödüllendir; alt sınıf kazanımı
        # bugünkü sınıfa doğrudan taşınmasın.
        class_ratio = min(1.20, base / target_base)
        value = 100.0 * ff * min(1.0, class_ratio) + 12.0 * max(0.0, class_ratio - 1.0)
        rw = _recency_weight(row, target_date, half_life_days=210.0)
        values.append(max(0.0, min(100.0, value)) * rw)
        weights.append(rw)
    if not weights:
        return 45.0
    observed = sum(values) / sum(weights)
    # Küçük örneklemde nötr seviyeye kontrollü yaklaşım.
    reliability = min(1.0, sum(weights) / 3.0)
    return max(0.0, min(100.0, 45.0 * (1.0 - reliability) + observed * reliability))


def _current_values(horse, race):
    meta = race.get("meta") if isinstance(race.get("meta"), dict) else {}
    target = {
        "surface": race.get("surface") or meta.get("surface", ""),
        "distance": race.get("distance") or meta.get("distance"),
        "condition": race.get("condition") or race.get("raceName") or meta.get("detail", ""),
        "date": race.get("date") or race.get("tarih"),
    }
    target_date = _dt(target.get("date"))
    if target_date is not None:
        prior = [r for r in _history(horse)
                 if _row_date(r) is not None and _row_date(r) < target_date]
    else:
        prior = []

    # Bugünkü start kulvarı öncelikle at kaydından, bulunamazsa yarış/meta
    # bilgisinden okunur.
    today_gate = _direct_gate(horse)
    if today_gate is None:
        today_gate = _direct_gate(race)
    if today_gate is None:
        today_gate = _direct_gate(meta)

    _legacy_cond_score, groups = calculate_condition_score(prior, target["condition"])
    cond_score = _condition_relative_score(prior, target["condition"], target_date)
    return {
        "prior_count": len(prior),
        "kosu_sarti_uyumu": cond_score,
        "kosu_sarti_gruplari": groups,
        "pist_mesafe": score_pist_mesafe(prior, target),
        "pist_performansi": score_pist_performansi(prior, target),
        "guncel_form": score_guncel_form(prior, target_date),
        "start_kulvar": score_start_kulvar(prior, target, today_gate),
    }


def calculate_bizim_ranking(horses, race):
    """Atları 5 bileşen ve tanımlı ağırlıklarla toplam 500 puan üzerinden sıralar.

    Ham bileşenler 0-100 aralığındadır. Ağırlık çarpanları sırasıyla
    1.00, 1.25, 1.00, 1.50 ve 0.25'tir.
    Girdi sözlükleri değiştirilmez.
    """
    if not isinstance(horses, list) or not horses or not isinstance(race, dict):
        return []

    results = []
    for idx, h in enumerate(horses):
        if not isinstance(h, dict):
            continue
        vals = _current_values(h, race)
        raw_components = {
            "01_kosu_sarti_uyumu": round(vals["kosu_sarti_uyumu"], 2),
            "02_pist_mesafe": round(vals["pist_mesafe"], 2),
            "03_pist_performansi": round(vals["pist_performansi"], 2),
            "06_guncel_form": round(vals["guncel_form"], 2),
            "05_start_kulvar": round(vals["start_kulvar"], 2),
        }
        dynamic_weights = _dynamic_weights(h, race, vals.get("prior_count", 0))
        # 500 puanlık gösterim korunur; dinamik yüzde ağırlıkları 5 ile
        # çarpılarak aynı toplam ölçeğe çevrilir.
        component_keys = {
            "01_kosu_sarti_uyumu": "kosu_sarti_uyumu",
            "02_pist_mesafe": "pist_mesafe",
            "03_pist_performansi": "pist_performansi",
            "06_guncel_form": "guncel_form",
            "05_start_kulvar": "start_kulvar",
        }
        components = {
            key: round(min(100.0, max(0.0, raw_components[key])) * dynamic_weights[source] * 5.0, 2)
            for key, source in component_keys.items()
        }
        score = round(min(500.0, sum(components.values())), 2)
        results.append({
            "horse_index": idx,
            "score": score,
            "bizim_skor": score,
            "label": "BİZİM SKOR",
            "components": components,
            "component_scores": raw_components,
            "condition_groups": {
                k: round(v, 2) for k, v in vals["kosu_sarti_gruplari"].items()
            },
            "model": {
                "method": "condition_adaptive_weighted_500_v3",
                "learning": False,
                "max_total": 500,
                "weights_percent": {k: round(v * 100, 2) for k, v in dynamic_weights.items()},
                "fixed_components": {
                    "kosu_sarti_uyumu": 100,
                    "pist_mesafe": 125,
                    "pist_performansi": 100,
                    "guncel_form": 150,
                    "start_kulvar": 25,
                },
                "minimum_prior_races": 0,
            },
        })
    results.sort(key=lambda x: (-x["score"], x["horse_index"]))
    for rank, item in enumerate(results, 1):
        item["rank"] = rank
    return results
