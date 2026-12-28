#!/usr/bin/env python3

import os
import json
import argparse
import statistics
import time
import tempfile

from pathlib import Path
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.request import Request, urlopen
from urllib.parse import urlencode


# ============================================================
# RADARR SUPER ANALYTICS 2.0
# ============================================================

RADARR_URL = os.getenv(
    "RADARR_URL", "http://localhost:7878/api/v3"
).rstrip("/")

RADARR_API_KEY = os.getenv("RADARR_API_KEY", "")
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")

CACHE_FILE = Path(os.getenv(
    "RADARR_CACHE_FILE", "/boot/config/plugins/radarr_cache.json"
))
MAX_WORKERS = 4
TOP_N = 10

parser = argparse.ArgumentParser()
parser.add_argument("--offline", action="store_true")
parser.add_argument("--refresh", action="store_true")
parser.add_argument("--top", type=int, default=TOP_N)
args = parser.parse_args()

TOP_N = max(1, args.top)

stats = Counter()


# ============================================================
# HELPER
# ============================================================

def section(title):
    print("\n" + "=" * 85)
    print(title)
    print("=" * 85)


def gb(size):
    return size / (1024 ** 3)


def avg(values):
    values = [v for v in values if v is not None]
    return statistics.mean(values) if values else None


def fmt(value):
    return f"{value:.1f}" if value is not None else "N/A"


def bar(percent, width=30):
    filled = min(width, round(percent / 100 * width))
    return "█" * filled + "░" * (width - filled)


def request_json(url, headers=None):
    req = Request(url, headers=headers or {})

    with urlopen(req, timeout=30) as response:
        return json.load(response)


def parse_score(value):
    if isinstance(value, dict):
        value = value.get(
            "tomato",
            value.get("score", value.get("rt"))
        )

    try:
        score = float(str(value).replace("%", ""))
        return score if 0 <= score <= 100 else None
    except (ValueError, TypeError):
        return None


# ============================================================
# SNAPSHOT MANAGEMENT
# ============================================================

def load_cache():
    if not CACHE_FILE.exists():
        return {}

    with CACHE_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise RuntimeError("Ungültiges Snapshot-Format")

    return data


def save_cache(cache):
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp = tempfile.mkstemp(
        dir=CACHE_FILE.parent,
        prefix=".radarr_cache_"
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp, CACHE_FILE)

    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ============================================================
# OMDB
# ============================================================

def get_tomato_score(imdb_id):
    params = urlencode({
        "apikey": OMDB_API_KEY,
        "i": imdb_id
    })

    try:
        data = request_json(
            f"https://www.omdbapi.com/?{params}"
        )

        if data.get("Response") != "True":
            error = data.get("Error", "Unknown error")

            if error == "Movie not found!":
                return imdb_id, None, "not_found"

            return imdb_id, None, "error"

        for rating in data.get("Ratings", []):
            if rating.get("Source") == "Rotten Tomatoes":
                score = parse_score(rating.get("Value"))
                return imdb_id, score, "success"

        return imdb_id, None, "no_rating"

    except Exception:
        return imdb_id, None, "error"


# ============================================================
# RADARR
# ============================================================

if not RADARR_API_KEY:
    raise SystemExit("RADARR_API_KEY fehlt.")

section("RADARR SUPER ANALYTICS 2.0")

started = time.time()

movies = request_json(
    f"{RADARR_URL}/movie",
    {"X-Api-Key": RADARR_API_KEY}
)

available = [m for m in movies if m.get("hasFile")]
missing = [m for m in movies if not m.get("hasFile")]

unique = {}
duplicates = []

for movie in available:
    key = (
        movie.get("imdbId")
        or movie.get("tmdbId")
        or movie["id"]
    )

    if key in unique:
        duplicates.append(movie)
    else:
        unique[key] = movie

library = list(unique.values())

print(f"Radarr-Einträge:      {len(movies)}")
print(f"Vorhandene Filme:     {len(available)}")
print(f"Eindeutige Filme:     {len(library)}")
print(f"Fehlende Filme:       {len(missing)}")
print(f"Duplikate:            {len(duplicates)}")

cache = load_cache()
initial_cache_size = len(cache)

print(f"Snapshot-Einträge:    {initial_cache_size}")


# ============================================================
# SNAPSHOT FIRST
# ============================================================

pending = set()

for movie in library:
    imdb_id = movie.get("imdbId")

    if not imdb_id:
        stats["no_imdb"] += 1
        continue

    if imdb_id in cache and not args.refresh:
        stats["cache_hits"] += 1
        continue

    if args.offline or not OMDB_API_KEY:
        stats["skipped"] += 1
        continue

    pending.add(imdb_id)

print(f"Cache-Treffer:        {stats['cache_hits']}")
print(f"Neue API-Abfragen:    {len(pending)}")

if pending:
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [
            pool.submit(get_tomato_score, imdb_id)
            for imdb_id in sorted(pending)
        ]

        for i, future in enumerate(as_completed(futures), 1):
            imdb_id, score, status = future.result()

            stats["api_calls"] += 1
            stats[status] += 1

            # API-Fehler niemals als fehlende Bewertung cachen.
            if status != "error":
                cache[imdb_id] = score

            print(
                f"\rOMDb: {i}/{len(pending)} | "
                f"Fehler: {stats['error']}",
                end="",
                flush=True
            )

            # Zwischenstände regelmäßig sichern.
            if i % 25 == 0:
                save_cache(cache)

    print()
    save_cache(cache)


# ============================================================
# NORMALIZE
# ============================================================

def rating(movie, source):
    value = movie.get("ratings", {}).get(source, {})
    try:
        result = float(value.get("value", 0))
        return result if result > 0 else None
    except (ValueError, TypeError, AttributeError):
        return None


for movie in library:
    movie["_rt"] = parse_score(
        cache.get(movie.get("imdbId"))
    )

    movie["_imdb"] = rating(movie, "imdb")
    movie["_tmdb"] = rating(movie, "tmdb")

    movie["_size"] = gb(
        movie.get("sizeOnDisk")
        or movie.get("movieFile", {}).get("size", 0)
    )

    movie["_quality"] = (
        movie.get("movieFile", {})
        .get("quality", {})
        .get("quality", {})
        .get("name", "Unknown")
    )


# ============================================================
# OVERVIEW
# ============================================================

section("01 | LIBRARY OVERVIEW")

total_size = sum(m["_size"] for m in library)
physical_size = sum(
    gb(m.get("sizeOnDisk")
       or m.get("movieFile", {}).get("size", 0))
    for m in available
)

print(f"Physischer Bestand:   {physical_size:,.2f} GiB")
print(f"Eindeutiger Bestand:  {total_size:,.2f} GiB")
print(f"Speicherbedarf:       {physical_size / 1024:.2f} TiB")
print(f"Durchschnitt/Film:    {fmt(avg([m['_size'] for m in library]))} GiB")
print(f"Ø Rotten Tomatoes:    {fmt(avg([m['_rt'] for m in library]))}%")
print(f"Ø IMDb:               {fmt(avg([m['_imdb'] for m in library]))}/10")
print(f"Ø TMDb:               {fmt(avg([m['_tmdb'] for m in library]))}/10")
print(f"Überwacht:            {sum(bool(m.get('monitored')) for m in movies)}")
print(f"Fehlend + überwacht:  {sum(bool(m.get('monitored')) for m in missing)}")

rated = sum(m["_rt"] is not None for m in library)
coverage = rated / max(1, len(library)) * 100

print(f"RT-Abdeckung:         {coverage:.1f}% ({rated}/{len(library)})")


# ============================================================
# RANKINGS
# ============================================================

def ranking(title, key, reverse=True, suffix=""):
    section(title)

    ranked = sorted(
        [m for m in library if m[key] is not None],
        key=lambda m: m[key],
        reverse=reverse
    )

    for i, m in enumerate(ranked[:TOP_N], 1):
        print(
            f"{i:>2}. {m['title'][:45]:45} "
            f"({m.get('year', 0)}) "
            f"{m[key]:>7.1f}{suffix:3} "
            f"{m['_size']:>8.2f} GiB"
        )


ranking("02 | TOP MOVIES - ROTTEN TOMATOES", "_rt", suffix="%")
ranking("03 | TOP MOVIES - IMDb", "_imdb")
ranking("04 | TOP MOVIES - TMDb", "_tmdb")
ranking("05 | WORST MOVIES - ROTTEN TOMATOES", "_rt", False, "%")
ranking("06 | LARGEST MOVIES", "_size", suffix="GiB")


# ============================================================
# GENRES
# ============================================================

section("07 | GENRE DISTRIBUTION")

genres = defaultdict(list)

for movie in library:
    for genre in set(movie.get("genres") or ["Unknown"]):
        genres[genre].append(movie)

print(
    f"{'Genre':18} {'Count':>6} {'Share':>8} "
    f"{'RT Ø':>8} {'IMDb Ø':>8} Distribution"
)

for genre, items in sorted(
    genres.items(),
    key=lambda x: len(x[1]),
    reverse=True
):
    share = len(items) / max(1, len(library)) * 100

    print(
        f"{genre[:18]:18} "
        f"{len(items):>6} "
        f"{share:>7.1f}% "
        f"{fmt(avg([m['_rt'] for m in items])):>8} "
        f"{fmt(avg([m['_imdb'] for m in items])):>8} "
        f"{bar(share)}"
    )

if genres:
    dominant = max(genres, key=lambda g: len(genres[g]))
    share = len(genres[dominant]) / max(1, len(library)) * 100

    print(f"\nDominantes Genre: {dominant} ({share:.1f}%)")

print("Hinweis: Mehrfachgenres können zusammen über 100% ergeben.")


# ============================================================
# DECADES
# ============================================================

section("08 | DECADE DISTRIBUTION")

decades = defaultdict(list)

for movie in library:
    year = movie.get("year", 0)

    if year > 0:
        decades[(year // 10) * 10].append(movie)

for decade, items in sorted(decades.items()):
    share = len(items) / max(1, len(library)) * 100

    print(
        f"{decade}s  "
        f"{len(items):>5} Filme  "
        f"{share:>6.1f}%  "
        f"RT Ø: {fmt(avg([m['_rt'] for m in items])):>5}  "
        f"{bar(share)}"
    )


# ============================================================
# DIRECTORS
# ============================================================

section("09 | MOST COMMON DIRECTORS")

directors = Counter()

for movie in library:
    director = movie.get("director")

    if director:
        directors[director] += 1

for director, count in directors.most_common(TOP_N):
    print(f"{director:45} {count:>5} Filme")

if not directors:
    print("Keine Regisseur-Daten von Radarr verfügbar.")


# ============================================================
# QUALITY
# ============================================================

section("10 | QUALITY DISTRIBUTION")

qualities = defaultdict(list)

for movie in library:
    qualities[movie["_quality"]].append(movie)

for quality, items in sorted(
    qualities.items(),
    key=lambda x: len(x[1]),
    reverse=True
):
    share = len(items) / max(1, len(library)) * 100
    size = sum(m["_size"] for m in items)

    print(
        f"{quality:25} "
        f"{len(items):>5} Filme "
        f"{share:>6.1f}% "
        f"{size:>10.2f} GiB "
        f"{bar(share, 20)}"
    )


# ============================================================
# COLLECTIONS
# ============================================================

section("11 | MOVIE COLLECTIONS")

collections = defaultdict(list)

for movie in movies:
    collection = movie.get("collection") or {}
    name = collection.get("title")

    if name:
        collections[name].append(movie)

for name, items in sorted(
    collections.items(),
    key=lambda x: len(x[1]),
    reverse=True
):
    owned = sum(bool(m.get("hasFile")) for m in items)

    print(
        f"{name[:50]:50} "
        f"{owned:>3}/{len(items):<3} vorhanden"
    )

print("\nVollständigkeit bezogen auf bekannte Radarr-Einträge.")


# ============================================================
# CLEANUP RECOMMENDATIONS
# ============================================================

section("12 | STORAGE CLEANUP CANDIDATES")

candidates = [
    m for m in library
    if m["_rt"] is not None
    and m["_rt"] < 40
    and m["_size"] >= 5
]

candidates.sort(key=lambda m: m["_size"], reverse=True)

for m in candidates[:TOP_N]:
    print(
        f"{m['title'][:45]:45} "
        f"RT: {m['_rt']:>5.1f}% "
        f"IMDb: {fmt(m['_imdb']):>5} "
        f"{m['_size']:>8.2f} GiB"
    )

print(
    f"\nPotenzielle Speicherersparnis: "
    f"{sum(m['_size'] for m in candidates):.2f} GiB"
)

print(f"Kandidaten insgesamt: {len(candidates)}")
print("Keine Filme wurden verändert oder gelöscht.")


# ============================================================
# DUPLICATES
# ============================================================

section("13 | DUPLICATES")

for movie in duplicates:
    print(
        f"{movie['title']} ({movie.get('year')}) "
        f"| {movie.get('path', '')}"
    )

if not duplicates:
    print("Keine doppelten Film-IDs gefunden.")


# ============================================================
# MISSING
# ============================================================

section("14 | MISSING MONITORED MOVIES")

for movie in sorted(missing, key=lambda m: m["title"]):
    if movie.get("monitored"):
        print(f"{movie['title']} ({movie.get('year')})")


# ============================================================
# SNAPSHOT STATISTICS
# ============================================================

section("15 | SNAPSHOT & API STATISTICS")

print(f"Snapshot:             {CACHE_FILE}")
print(f"Einträge vorher:      {initial_cache_size}")
print(f"Einträge nachher:     {len(cache)}")
print(f"Cache-Treffer:        {stats['cache_hits']}")
print(f"API-Abfragen:         {stats['api_calls']}")
print(f"Erfolgreich:          {stats['success']}")
print(f"Ohne Bewertung:       {stats['no_rating']}")
print(f"Nicht gefunden:       {stats['not_found']}")
print(f"API-Fehler:           {stats['error']}")
print(f"Ohne IMDb-ID:         {stats['no_imdb']}")
print(f"Übersprungen:         {stats['skipped']}")
print(f"Laufzeit:             {time.time() - started:.2f} Sekunden")

section("ANALYSIS COMPLETE")
