"""TMDB v3 API client, sanitization helpers, and persistent CSV cache."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import database as db
except ImportError:
    import database as db

TMDB_BASE_URL = 'https://api.themoviedb.org/3'
TMDB_IMAGE_BASE = 'https://image.tmdb.org/t/p'
DEFAULT_ENV_PATH = db.BASE_DIR.parent / '.env'
CACHE_FOLDER = 'TMDB API Cache'
CACHE_FILENAME = 'tmdb_api_cache.csv'
FEEDS = ('popular', 'now_playing', 'top_rated', 'upcoming')
CACHE_FIELDNAMES = [
    'id', 'title', 'budget', 'revenue', 'vote_average', 'vote_count', 'genres',
    'overview', 'tagline', 'release_date', 'runtime', 'imdb_id', 'poster_path',
    'backdrop_path', 'homepage', 'trailer_key', 'cast', 'directors', 'include_in_values', 'updated_at',
]
_CACHE_LOCK = threading.Lock()


class TmdbApiError(RuntimeError):
    """Raised when TMDB API requests fail or return invalid payloads."""


def clean_text(value, max_length=5000):
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() in ('nan', 'none', 'null'):
        return None
    return text[:max_length]


def clean_imdb_id(value):
    text = clean_text(value, 32)
    if text and re.fullmatch(r'tt\d{5,12}', text):
        return text
    return None


def clean_image_path(value):
    text = clean_text(value, 300)
    if text and re.fullmatch(r'/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)', text, re.IGNORECASE):
        return text
    return None


def clean_homepage(value):
    text = clean_text(value, 500)
    if not text or any(ch.isspace() for ch in text):
        return None
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme in ('http', 'https') and parsed.netloc:
        return text
    return None


def clean_trailer_key(value):
    text = clean_text(value, 32)
    if text and re.fullmatch(r'[A-Za-z0-9_-]{6,20}', text):
        return text
    return None


def clean_runtime(value):
    if value is None or str(value).strip() in ('', 'nan', 'NaN', 'None'):
        return None
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if 0 <= n <= 10000 else None


def clean_release_date(value):
    text = clean_text(value, 20)
    if text and re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        return text
    return None


def load_env_file(env_path=DEFAULT_ENV_PATH):
    values = {}
    path = Path(env_path)
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, val = line.split('=', 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def get_credentials(env_path=DEFAULT_ENV_PATH):
    file_env = load_env_file(env_path)
    read_token = (os.environ.get('TMDB_READ_TOKEN') or file_env.get('TMDB_READ_TOKEN') or '').strip()
    api_key = (os.environ.get('TMDB_API_KEY') or file_env.get('TMDB_API_KEY') or '').strip()
    return {'read_token': read_token or None, 'api_key': api_key or None}


def has_credentials(env_path=DEFAULT_ENV_PATH):
    creds = get_credentials(env_path)
    return bool(creds['read_token'] or creds['api_key'])


def cache_file(cache_dir):
    return Path(cache_dir) / CACHE_FILENAME


def default_cache_dir(data_dir):
    return Path(data_dir) / CACHE_FOLDER


def _request_json(endpoint, params=None, credentials=None, timeout=8):
    creds = credentials or {}
    if not creds.get('read_token') and not creds.get('api_key'):
        raise TmdbApiError('TMDB API credentials are not configured in .env.')
    query = dict(params or {})
    headers = {'Accept': 'application/json', 'User-Agent': 'FilmReelationalData/1.0'}
    if creds.get('read_token'):
        headers['Authorization'] = f"Bearer {creds['read_token']}"
    else:
        query['api_key'] = creds['api_key']
    url = f'{TMDB_BASE_URL}{endpoint}'
    if query:
        url += '?' + urllib.parse.urlencode(query)
    for attempt in range(4):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 3:
                retry_after = exc.headers.get('Retry-After') if exc.headers else None
                try:
                    delay = max(1.0, min(float(retry_after or 2.0), 10.0))
                except ValueError:
                    delay = 2.0 * (attempt + 1)
                time.sleep(delay)
                continue
            if exc.code == 401:
                raise TmdbApiError('TMDB rejected the API credentials (HTTP 401). Check your .env file.') from exc
            if exc.code == 404:
                raise TmdbApiError('Movie not found on TMDB (HTTP 404).') from exc
            if exc.code == 429:
                raise TmdbApiError('TMDB API rate limit reached (HTTP 429). Try again shortly.') from exc
            raise TmdbApiError(f'TMDB API request failed (HTTP {exc.code}).') from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise TmdbApiError(f'Could not reach TMDB API: {exc}') from exc


def pick_trailer_key(videos_payload):
    results = (videos_payload or {}).get('results') or []
    youtube = [v for v in results if isinstance(v, dict) and v.get('site') == 'YouTube' and clean_trailer_key(v.get('key'))]
    if not youtube:
        return None
    youtube.sort(
        key=lambda v: (
            v.get('type') == 'Trailer',
            bool(v.get('official')),
            v.get('type') == 'Teaser',
            v.get('size') or 0,
        ),
        reverse=True,
    )
    return clean_trailer_key(youtube[0].get('key'))


def normalize_movie_payload(payload):
    if not isinstance(payload, dict) or not payload.get('id'):
        raise TmdbApiError('Invalid movie payload received from TMDB.')
    mid = int(payload['id'])
    title = clean_text(payload.get('title') or payload.get('original_title'), 300)
    if not title:
        raise TmdbApiError(f'TMDB movie #{mid} returned no title.')

    def non_neg_int(val):
        try:
            n = int(val)
            return n if 0 <= n <= 9223372036854775807 else None
        except (TypeError, ValueError):
            return None

    def rating(val):
        try:
            n = float(val)
            return round(n, 3) if 0 <= n <= 10 else None
        except (TypeError, ValueError):
            return None

    genres = []
    for g in payload.get('genres') or []:
        if isinstance(g, dict) and g.get('id') and clean_text(g.get('name'), 100):
            try:
                gid = int(g['id'])
                if gid > 0:
                    genres.append({'id': gid, 'name': clean_text(g['name'], 100)})
            except (TypeError, ValueError):
                continue

    cast = []
    for idx, member in enumerate((payload.get('credits') or {}).get('cast') or []):
        if not isinstance(member, dict):
            continue
        try:
            aid = int(member.get('id'))
            name = clean_text(member.get('name'), 300)
            if aid <= 0 or not name:
                continue
        except (TypeError, ValueError):
            continue
        role = clean_text(member.get('character'), 1000) or 'Unknown role'
        order = member.get('order')
        try:
            credit_order = max(0, int(order)) if order is not None else idx
        except (TypeError, ValueError):
            credit_order = idx
        cast.append({'id': aid, 'name': name, 'character': role, 'order': credit_order})

    directors = []
    seen_directors = set()
    for member in (payload.get('credits') or {}).get('crew') or []:
        if not isinstance(member, dict):
            continue
        if clean_text(member.get('job'), 100) != 'Director':
            continue
        try:
            did = int(member.get('id'))
            name = clean_text(member.get('name'), 300)
            if did <= 0 or not name or did in seen_directors:
                continue
        except (TypeError, ValueError):
            continue
        seen_directors.add(did)
        directors.append({'id': did, 'name': name})

    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {
        'id': mid,
        'title': title,
        'budget': non_neg_int(payload.get('budget')),
        'revenue': non_neg_int(payload.get('revenue')),
        'vote_average': rating(payload.get('vote_average')),
        'vote_count': non_neg_int(payload.get('vote_count')),
        'genres': genres,
        'cast': cast,
        'directors': directors,
        'overview': clean_text(payload.get('overview'), 5000),
        'tagline': clean_text(payload.get('tagline'), 500),
        'release_date': clean_release_date(payload.get('release_date')),
        'runtime': clean_runtime(payload.get('runtime')),
        'imdb_id': clean_imdb_id(payload.get('imdb_id')),
        'poster_path': clean_image_path(payload.get('poster_path')),
        'backdrop_path': clean_image_path(payload.get('backdrop_path')),
        'homepage': clean_homepage(payload.get('homepage')),
        'trailer_key': pick_trailer_key(payload.get('videos')),
        'updated_at': now,
    }


def fetch_movie(movie_id, credentials, include_credits=False):
    append = 'videos,credits' if include_credits else 'videos'
    return _request_json(f'/movie/{int(movie_id)}', {'append_to_response': append}, credentials=credentials)


def fetch_movie_list(feed, page, credentials):
    if feed not in FEEDS:
        raise TmdbApiError('Choose a valid TMDB feed.')
    return _request_json(f'/movie/{feed}', {'page': int(page)}, credentials=credentials)


def upsert_media(c, movie_id, media, media_source, prefer_new=True):
    """Store display metadata; when prefer_new is False, only fill NULL fields."""
    if prefer_new:
        sql = '''INSERT INTO film_media(
                    movie_id, overview, tagline, release_date, runtime,
                    imdb_id, poster_path, backdrop_path, homepage, trailer_key, media_source, updated_at
                 ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(movie_id) DO UPDATE SET
                    overview=COALESCE(excluded.overview, film_media.overview),
                    tagline=COALESCE(excluded.tagline, film_media.tagline),
                    release_date=COALESCE(excluded.release_date, film_media.release_date),
                    runtime=COALESCE(excluded.runtime, film_media.runtime),
                    imdb_id=COALESCE(excluded.imdb_id, film_media.imdb_id),
                    poster_path=COALESCE(excluded.poster_path, film_media.poster_path),
                    backdrop_path=COALESCE(excluded.backdrop_path, film_media.backdrop_path),
                    homepage=COALESCE(excluded.homepage, film_media.homepage),
                    trailer_key=COALESCE(excluded.trailer_key, film_media.trailer_key),
                    media_source=excluded.media_source,
                    updated_at=COALESCE(excluded.updated_at, film_media.updated_at)'''
    else:
        sql = '''INSERT INTO film_media(
                    movie_id, overview, tagline, release_date, runtime,
                    imdb_id, poster_path, backdrop_path, homepage, trailer_key, media_source, updated_at
                 ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(movie_id) DO UPDATE SET
                    overview=COALESCE(film_media.overview, excluded.overview),
                    tagline=COALESCE(film_media.tagline, excluded.tagline),
                    release_date=COALESCE(film_media.release_date, excluded.release_date),
                    runtime=COALESCE(film_media.runtime, excluded.runtime),
                    imdb_id=COALESCE(film_media.imdb_id, excluded.imdb_id),
                    poster_path=COALESCE(film_media.poster_path, excluded.poster_path),
                    backdrop_path=COALESCE(film_media.backdrop_path, excluded.backdrop_path),
                    homepage=COALESCE(film_media.homepage, excluded.homepage),
                    trailer_key=COALESCE(film_media.trailer_key, excluded.trailer_key),
                    updated_at=COALESCE(film_media.updated_at, excluded.updated_at)'''
    c.execute(sql, (
        movie_id,
        media.get('overview'),
        media.get('tagline'),
        media.get('release_date'),
        media.get('runtime'),
        media.get('imdb_id'),
        media.get('poster_path'),
        media.get('backdrop_path'),
        media.get('homepage'),
        media.get('trailer_key'),
        media_source,
        media.get('updated_at'),
    ))


def apply_api_values(c, movie):
    """Insert or refresh the tmdb_api source record, genres, and cast for one movie."""
    mid = movie['id']
    existed = bool(c.execute('SELECT 1 FROM films WHERE id=?', (mid,)).fetchone())
    c.execute('INSERT OR IGNORE INTO films(id,title) VALUES(?,?)', (mid, movie['title']))
    values = {
        'title': movie['title'],
        'budget': movie.get('budget'),
        'revenue': movie.get('revenue'),
        'vote_average': movie.get('vote_average'),
        'vote_count': movie.get('vote_count'),
    }
    signature = json.dumps(values, sort_keys=True, ensure_ascii=False)
    c.execute("DELETE FROM film_values WHERE movie_id=? AND source='tmdb_api'", (mid,))
    c.execute('''INSERT INTO film_values(movie_id,source,title,budget,revenue,vote_average,vote_count,signature)
                 VALUES(?,'tmdb_api',?,?,?,?,?,?)''', (mid, values['title'], values['budget'], values['revenue'],
                                                      values['vote_average'], values['vote_count'], signature))
    for genre in movie.get('genres') or []:
        c.execute('INSERT OR IGNORE INTO catalog_genres(id,name) VALUES(?,?)', (genre['id'], genre['name']))
        c.execute("INSERT OR IGNORE INTO film_genres(movie_id,genre_id,source) VALUES(?,?,'tmdb_api')", (mid, genre['id']))
    for member in movie.get('cast') or []:
        c.execute('INSERT OR IGNORE INTO people(id,name) VALUES(?,?)', (member['id'], member['name']))
        c.execute("INSERT OR IGNORE INTO cast_roles(movie_id,actor_id,role,source,credit_order) VALUES(?,?,?,'tmdb_api',?)",
                  (mid, member['id'], member['character'], member.get('order', 0)))
    for director in movie.get('directors') or []:
        c.execute('INSERT OR IGNORE INTO people(id,name) VALUES(?,?)', (director['id'], director['name']))
        c.execute("INSERT OR IGNORE INTO film_directors(movie_id,director_id,source) VALUES(?,?,'tmdb_api')",
                  (mid, director['id']))
    return not existed


def save_cache_entries(cache_dir, entries):
    if not entries:
        return
    path = cache_file(cache_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _CACHE_LOCK:
        existing = {}
        if path.is_file():
            with path.open(encoding='utf-8-sig', newline='') as handle:
                for row in csv.DictReader(handle):
                    if row.get('id'):
                        existing[str(row['id'])] = row
        for entry in entries:
            key = str(entry['id'])
            prev = existing.get(key, {})
            existing[key] = {
                'id': key,
                'title': entry['title'],
                'budget': '' if entry.get('budget') is None else str(entry['budget']),
                'revenue': '' if entry.get('revenue') is None else str(entry['revenue']),
                'vote_average': '' if entry.get('vote_average') is None else str(entry['vote_average']),
                'vote_count': '' if entry.get('vote_count') is None else str(entry['vote_count']),
                'genres': json.dumps(entry.get('genres') or [], ensure_ascii=False),
                'overview': entry.get('overview') or '',
                'tagline': entry.get('tagline') or '',
                'release_date': entry.get('release_date') or '',
                'runtime': '' if entry.get('runtime') is None else str(entry['runtime']),
                'imdb_id': entry.get('imdb_id') or '',
                'poster_path': entry.get('poster_path') or '',
                'backdrop_path': entry.get('backdrop_path') or '',
                'homepage': entry.get('homepage') or '',
                'trailer_key': entry.get('trailer_key') or '',
                'cast': json.dumps(entry.get('cast') or [], ensure_ascii=False) if entry.get('cast') else prev.get('cast', '[]'),
                'directors': json.dumps(entry.get('directors') or [], ensure_ascii=False) if entry.get('directors') else prev.get('directors', '[]'),
                'include_in_values': '1' if (entry.get('include_in_values') or prev.get('include_in_values') == '1') else '0',
                'updated_at': entry.get('updated_at') or prev.get('updated_at') or '',
            }
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.tmdb-cache-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
                writer = csv.DictWriter(handle, fieldnames=CACHE_FIELDNAMES)
                writer.writeheader()
                for key in sorted(existing, key=lambda x: int(x) if x.lstrip('-').isdigit() else 0):
                    writer.writerow(existing[key])
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def enrich_movie(c, cache_dir, movie_id, credentials, include_values=False, include_credits=False, fetcher=None):
    raw = (fetcher or fetch_movie)(movie_id, credentials, include_credits=include_credits)
    movie = normalize_movie_payload(raw)
    movie['include_in_values'] = include_values
    is_new = False
    if include_values:
        is_new = apply_api_values(c, movie)
    upsert_media(c, movie['id'], movie, 'tmdb_api', prefer_new=True)
    save_cache_entries(cache_dir, [movie])
    return movie, is_new


def batch_enrich(db_path, cache_dir, credentials, limit=25, include_values=True, fetcher=None):
    limit = max(1, min(int(limit), 200))
    enriched = 0
    failed = 0
    errors = []
    with db.connection(db_path) as c:
        rows = c.execute('''
            SELECT f.id, COALESCE(MAX(fv.vote_count), 0) AS votes
            FROM films f
            LEFT JOIN film_media fm ON fm.movie_id = f.id
            LEFT JOIN film_values fv ON fv.movie_id = f.id
            WHERE f.id > 0 AND (fm.movie_id IS NULL OR fm.media_source != 'tmdb_api')
            GROUP BY f.id
            ORDER BY votes DESC, f.id
            LIMIT ?
        ''', (limit,)).fetchall()
        movie_ids = [r[0] for r in rows]
        for mid in movie_ids:
            try:
                enrich_movie(c, cache_dir, mid, credentials, include_values=include_values,
                             include_credits=False, fetcher=fetcher)
                enriched += 1
            except TmdbApiError as exc:
                failed += 1
                if len(errors) < 5:
                    errors.append(f'#{mid}: {exc}')
        if enriched and include_values:
            db.bump_version(c)
    return {'requested': len(movie_ids), 'enriched': enriched, 'failed': failed, 'errors': errors}


def backfill_directors(db_path, cache_dir, credentials, limit=250, workers=8, fetcher=None):
    """Fetch credits for TMDB-API-cached movies that do not yet have director records."""
    limit = max(1, min(int(limit), 5000))
    workers = max(1, min(int(workers), 12))
    with db.connection(db_path) as c:
        rows = c.execute('''
            SELECT fv.movie_id
            FROM film_values fv
            LEFT JOIN film_directors fd ON fd.movie_id = fv.movie_id
            WHERE fv.source = 'tmdb_api' AND fv.movie_id > 0 AND fd.movie_id IS NULL
            GROUP BY fv.movie_id
            ORDER BY MAX(COALESCE(fv.vote_count, 0)) DESC, fv.movie_id
            LIMIT ?
        ''', (limit,)).fetchall()
        movie_ids = [r[0] for r in rows]
    if not movie_ids:
        return {'requested': 0, 'updated': 0, 'failed': 0, 'errors': []}
    fetch_fn = fetcher or fetch_movie
    updated = 0
    failed = 0
    errors = []
    cache_entries = []

    def fetch_one(mid):
        try:
            raw = fetch_fn(mid, credentials, include_credits=True)
            movie = normalize_movie_payload(raw)
            movie['include_in_values'] = True
            return mid, movie, None
        except TmdbApiError as exc:
            return mid, None, str(exc)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = [future.result() for future in as_completed([pool.submit(fetch_one, mid) for mid in movie_ids])]

    with db.connection(db_path) as c:
        for mid, movie, err in results:
            if movie is not None:
                apply_api_values(c, movie)
                upsert_media(c, movie['id'], movie, 'tmdb_api', prefer_new=True)
                cache_entries.append(movie)
                updated += 1
            else:
                failed += 1
                if len(errors) < 5:
                    errors.append(f'#{mid}: {err}')
        if updated:
            db.bump_version(c)
    save_cache_entries(cache_dir, cache_entries)
    return {'requested': len(movie_ids), 'updated': updated, 'failed': failed, 'errors': errors}


def import_feed(db_path, cache_dir, credentials, feed='popular', pages=1, fetcher=None, list_fetcher=None):
    if feed not in FEEDS:
        raise TmdbApiError('Choose a valid TMDB feed.')
    pages = max(1, min(int(pages), 5))
    seen_ids = []
    for page in range(1, pages + 1):
        listing = (list_fetcher or fetch_movie_list)(feed, page, credentials)
        for item in listing.get('results') or []:
            try:
                mid = int(item.get('id'))
                if mid > 0 and mid not in seen_ids:
                    seen_ids.append(mid)
            except (TypeError, ValueError):
                continue
    imported = 0
    new_movies = 0
    failed = 0
    errors = []
    with db.connection(db_path) as c:
        for mid in seen_ids:
            try:
                _, is_new = enrich_movie(c, cache_dir, mid, credentials, include_values=True,
                                         include_credits=True, fetcher=fetcher)
                imported += 1
                new_movies += int(is_new)
            except TmdbApiError as exc:
                failed += 1
                if len(errors) < 5:
                    errors.append(f'#{mid}: {exc}')
        if imported:
            db.bump_version(c)
    return {'feed': feed, 'pages': pages, 'imported': imported, 'new_movies': new_movies,
            'updated_movies': imported - new_movies, 'failed': failed, 'errors': errors}


def cache_summary(cache_dir):
    path = cache_file(cache_dir)
    if not path.is_file():
        return {'exists': False, 'rows': 0, 'path': str(path)}
    with path.open(encoding='utf-8-sig', newline='') as handle:
        count = sum(1 for _ in csv.DictReader(handle))
    return {'exists': True, 'rows': count, 'path': str(path)}


def discover_year_page(year, page, credentials, min_votes=50):
    return _request_json(
        '/discover/movie',
        {
            'primary_release_date.gte': f'{int(year)}-01-01',
            'primary_release_date.lte': f'{int(year)}-12-31',
            'vote_count.gte': int(min_votes),
            'sort_by': 'vote_count.desc',
            'include_adult': 'false',
            'page': int(page),
        },
        credentials=credentials,
    )


def cached_value_ids(cache_dir):
    path = cache_file(cache_dir)
    if not path.is_file():
        return set()
    ids = set()
    with _CACHE_LOCK:
        with path.open(encoding='utf-8-sig', newline='') as handle:
            for row in csv.DictReader(handle):
                if row.get('include_in_values') == '1' and (row.get('id') or '').isdigit():
                    ids.add(int(row['id']))
    return ids


def discover_sync(
    db_path,
    cache_dir,
    credentials,
    from_year=2018,
    to_year=2026,
    min_votes=50,
    max_per_year=None,
    skip_cached=True,
    workers=8,
    fetcher=None,
    discover_fetcher=None,
    progress_callback=None,
    stop_event=None,
    rebuild_similarity_fn=None,
):
    """Discover and import TMDB movies year by year with polite concurrency and resumable caching."""
    from_year = int(from_year)
    to_year = int(to_year)
    min_votes = max(0, int(min_votes))
    if from_year > to_year:
        raise TmdbApiError('Start year must be less than or equal to end year.')
    workers = max(1, min(int(workers), 12))
    started = time.monotonic()

    status = {
        'state': 'running',
        'phase': 'discovering',
        'from_year': from_year,
        'to_year': to_year,
        'min_votes': min_votes,
        'current_year': from_year,
        'discovered': 0,
        'skipped_cached': 0,
        'total': 0,
        'completed': 0,
        'new_movies': 0,
        'updated_movies': 0,
        'failed': 0,
        'percent': 0.0,
        'message': f'Discovering {from_year}–{to_year} movies (≥{min_votes} votes)…',
        'errors': [],
        'elapsed_seconds': 0.0,
    }

    def emit():
        status['elapsed_seconds'] = round(time.monotonic() - started, 1)
        if progress_callback:
            progress_callback(dict(status))

    emit()
    already_cached = cached_value_ids(cache_dir) if skip_cached else set()
    to_fetch = []
    seen = set()

    for year in range(from_year, to_year + 1):
        if stop_event and stop_event.is_set():
            status.update(state='cancelled', phase='cancelled', message='Stopped during discovery.')
            emit()
            return status
        status['current_year'] = year
        status['message'] = f'Scanning TMDB releases for {year}…'
        emit()
        page = 1
        total_pages = 1
        year_collected = 0
        while page <= min(total_pages, 500):
            if stop_event and stop_event.is_set():
                break
            payload = (discover_fetcher or discover_year_page)(year, page, credentials, min_votes=min_votes)
            total_pages = int(payload.get('total_pages') or 1)
            results = payload.get('results') or []
            if not results:
                break
            for item in results:
                try:
                    mid = int(item.get('id'))
                except (TypeError, ValueError):
                    continue
                if mid <= 0 or mid in seen:
                    continue
                seen.add(mid)
                year_collected += 1
                status['discovered'] += 1
                if mid in already_cached:
                    status['skipped_cached'] += 1
                else:
                    to_fetch.append((year, mid))
                if max_per_year and year_collected >= max_per_year:
                    break
            if max_per_year and year_collected >= max_per_year:
                break
            page += 1
        emit()

    status['total'] = len(to_fetch)
    if not to_fetch:
        status.update(
            state='completed',
            phase='done',
            percent=100.0,
            message=f"All {status['discovered']:,} discovered movies are already cached." if status['discovered']
            else f'No movies matched {from_year}–{to_year} with ≥{min_votes} votes.',
        )
        emit()
        return status

    status['phase'] = 'importing'
    status['message'] = f'Importing {len(to_fetch):,} movies from TMDB…'
    emit()

    fetch_fn = fetcher or fetch_movie

    def fetch_one(item):
        year, mid = item
        if stop_event and stop_event.is_set():
            return year, mid, None, None
        try:
            raw = fetch_fn(mid, credentials, include_credits=True)
            movie = normalize_movie_payload(raw)
            movie['include_in_values'] = True
            return year, mid, movie, None
        except TmdbApiError as exc:
            return year, mid, None, str(exc)

    pending_batch = []

    def flush_batch():
        if not pending_batch:
            return
        with db.connection(db_path) as c:
            for movie in pending_batch:
                is_new = apply_api_values(c, movie)
                upsert_media(c, movie['id'], movie, 'tmdb_api', prefer_new=True)
                status['new_movies'] += int(is_new)
                status['updated_movies'] += int(not is_new)
            db.bump_version(c)
        save_cache_entries(cache_dir, pending_batch)
        pending_batch.clear()

    chunk_size = 50
    for start_idx in range(0, len(to_fetch), chunk_size):
        if stop_event and stop_event.is_set():
            break
        chunk = to_fetch[start_idx:start_idx + chunk_size]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(fetch_one, item) for item in chunk]
            for future in as_completed(futures):
                year, mid, movie, err = future.result()
                status['current_year'] = year
                if movie is not None:
                    pending_batch.append(movie)
                elif err is not None:
                    status['failed'] += 1
                    if len(status['errors']) < 5:
                        status['errors'].append(f'#{mid}: {err}')
                if movie is not None or err is not None:
                    status['completed'] += 1
                if len(pending_batch) >= 25:
                    flush_batch()
                status['percent'] = round(100.0 * status['completed'] / max(1, status['total']), 1)
                status['message'] = (
                    f"Importing {year}: {status['completed']:,} / {status['total']:,} movies "
                    f"({status['new_movies']:,} new, {status['updated_movies']:,} updated)"
                )
                emit()
        flush_batch()

    if stop_event and stop_event.is_set():
        status.update(state='cancelled', phase='cancelled',
                      message=f"Stopped after {status['completed']:,} / {status['total']:,} movies ({status['new_movies']:,} new saved).")
        emit()
        return status

    if rebuild_similarity_fn and (status['new_movies'] or status['updated_movies']):
        status.update(phase='indexing', message='Rebuilding similarity index for updated catalog…')
        emit()
        indexed = rebuild_similarity_fn(db_path)
        status['indexed_movies'] = indexed

    status.update(
        state='completed',
        phase='done',
        percent=100.0,
        message=(
            f"Completed {from_year}–{to_year} sync: {status['new_movies']:,} new, "
            f"{status['updated_movies']:,} updated"
            + (f", {status['skipped_cached']:,} skipped (cached)" if status['skipped_cached'] else '')
            + (f", {status['failed']:,} failed" if status['failed'] else '')
            + '.'
        ),
    )
    emit()
    return status


class DiscoverJobManager:
    """In-process background job coordinator for Settings UI TMDB Discover sync."""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = {}
        self._stops = {}

    def status(self, key):
        with self._lock:
            return dict(self._jobs.get(key) or {'state': 'idle', 'phase': 'idle', 'percent': 0.0, 'message': 'No sync running.'})

    def is_running(self, key):
        with self._lock:
            return (self._jobs.get(key) or {}).get('state') == 'running'

    def cancel(self, key):
        with self._lock:
            stop = self._stops.get(key)
            if stop:
                stop.set()
                return True
        return False

    def start(self, key, db_path, cache_dir, credentials, **kwargs):
        with self._lock:
            if (self._jobs.get(key) or {}).get('state') == 'running':
                return False
            stop_event = threading.Event()
            self._stops[key] = stop_event
            self._jobs[key] = {
                'state': 'running',
                'phase': 'discovering',
                'from_year': kwargs.get('from_year', 2018),
                'to_year': kwargs.get('to_year', 2026),
                'min_votes': kwargs.get('min_votes', 50),
                'current_year': kwargs.get('from_year', 2018),
                'discovered': 0,
                'skipped_cached': 0,
                'total': 0,
                'completed': 0,
                'new_movies': 0,
                'updated_movies': 0,
                'failed': 0,
                'percent': 0.0,
                'message': 'Starting TMDB year-by-year discovery…',
                'errors': [],
                'elapsed_seconds': 0.0,
            }

        def on_progress(snapshot):
            with self._lock:
                self._jobs[key] = snapshot

        def runner():
            try:
                discover_sync(
                    db_path, cache_dir, credentials,
                    progress_callback=on_progress,
                    stop_event=stop_event,
                    **kwargs,
                )
            except Exception as exc:
                with self._lock:
                    current = dict(self._jobs.get(key) or {})
                    current.update(state='failed', phase='failed', message=str(exc))
                    self._jobs[key] = current

        thread = threading.Thread(target=runner, daemon=True, name='tmdb-discover-sync')
        thread.start()
        return True


JOB_MANAGER = DiscoverJobManager()
