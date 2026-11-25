"""Small, explainable sparse movie vectors; building the catalog index is explicit."""
from collections import Counter, OrderedDict, defaultdict
from functools import lru_cache
import gzip
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time

try:
    from . import database as db
except ImportError:
    import database as db

FORMAT = 2
GROUPS = ('genre', 'actor', 'director', 'title')
DEFAULT_WEIGHTS = {'genre': 4.0, 'actor': 3.0, 'director': 3.0, 'title': 1.0}
EQUAL_WEIGHTS = {'genre': 1.0, 'actor': 1.0, 'director': 1.0, 'title': 1.0}
MAX_WEIGHT = 5.0
_LOOKUP_CACHE = OrderedDict()
_LOOKUP_LOCK = threading.Lock()


def index_path(database):
    return Path(str(database) + '.similarity.json.gz')


def normalize_weights(weights=None):
    if weights is None:
        return dict(DEFAULT_WEIGHTS)
    out = {}
    for group in GROUPS:
        raw = weights.get(group, DEFAULT_WEIGHTS[group])
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = DEFAULT_WEIGHTS[group]
        if not math.isfinite(val):
            val = DEFAULT_WEIGHTS[group]
        out[group] = max(0.0, min(MAX_WEIGHT, val))
    return out


def documents(c, ids=None):
    """Keep source-specific title variants, deduplicate cast, director, and genre identities."""
    films = {r['id']: {'id': r['id'], 'title': r['title'], 'tokens': set()} for r in
             c.execute('SELECT id,title FROM films' + (' WHERE id IN (' + ','.join('?' for _ in ids) + ')' if ids else ''), ids or [])}
    if not films:
        return []
    def rows(sql):
        # Sample reads use indexed movie IDs rather than scanning all catalog edges.
        if ids:
            sql += ' WHERE movie_id IN (' + ','.join('?' for _ in ids) + ')'
        return c.execute(sql, ids or [])
    for film in films.values():
        film['tokens'].update('title:' + token for token in re.findall(r'\w+', film['title'].casefold()))
    for row in rows('SELECT movie_id,title FROM film_values'):
        films[row['movie_id']]['tokens'].update('title:' + token for token in re.findall(r'\w+', row['title'].casefold()))
    for table, field, prefix in [
        ('cast_roles', 'actor_id', 'actor'),
        ('film_directors', 'director_id', 'director'),
        ('film_genres', 'genre_id', 'genre'),
    ]:
        for row in rows(f'SELECT movie_id,{field} FROM {table}'):
            films[row['movie_id']]['tokens'].add(f'{prefix}:{row[field]}')
    return list(films.values())


def vectorize(docs):
    counts = Counter(token for doc in docs for token in doc['tokens'])
    total = len(docs)
    for doc in docs:
        groups = defaultdict(dict)
        for token in sorted(doc['tokens']):
            groups[token.split(':', 1)[0]][token] = math.log((1 + total) / (1 + counts[token])) + 1
        weights = {}
        # Unit-normalize each group separately so query-time weights stay exact without rebuilding.
        for group in groups.values():
            norm = math.sqrt(sum(value * value for value in group.values()))
            weights.update({token: value / norm for token, value in group.items()})
        doc['groups'] = sorted(groups.keys())
        doc['vector'] = weights
        del doc['tokens']
    return docs


def benchmark(database, sample=1500):
    """Read-only stratified sample; never builds or writes the full index."""
    with db.connection(database) as c:
        ids = [r[0] for r in c.execute('SELECT id FROM films ORDER BY id')]
        selected = ids[::max(1, len(ids) // sample)][:sample]
        started = time.perf_counter()
        docs = vectorize(documents(c, selected))
        vectors_seconds = time.perf_counter() - started
    started = time.perf_counter()
    payload = json.dumps(docs).encode()
    compressed = gzip.compress(payload)
    serialization_seconds = time.perf_counter() - started
    scale = len(ids) / max(1, len(docs))
    estimate = (vectors_seconds + serialization_seconds) * scale
    return dict(movies=len(ids), sample=len(docs), sample_seconds=round(vectors_seconds + serialization_seconds, 3),
                estimated_seconds=round(estimate, 1), estimated_compressed_mb=round(len(compressed)*scale/1024**2, 1))


def build(database):
    """Explicit CLI action only; atomically publish an index of one catalog snapshot."""
    with db.connection(database) as c:
        c.execute('BEGIN')
        version = db.version(c)
        docs = vectorize(documents(c))
    path = index_path(database)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.similarity-')
    try:
        with os.fdopen(fd, 'wb') as raw:
            with gzip.GzipFile(fileobj=raw, mode='wb') as zipped:
                zipped.write(json.dumps(dict(format=FORMAT, version=version, movies=docs)).encode())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)
    return len(docs)


@lru_cache(maxsize=2)
def _load(path, stamp, size):
    with gzip.open(path, 'rt') as handle:
        return json.load(handle)


def load(database, version):
    path = index_path(database)
    if not path.exists():return None
    stat = path.stat()
    try:
        payload = _load(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, EOFError):
        return None
    if not isinstance(payload, dict):return None
    if payload.get('format') != FORMAT or payload.get('version') != version:return None
    return payload['movies']


def inspect(database, version):
    """Describe index presence, freshness, and size without raising on corrupt files."""
    path = index_path(database)
    if not path.exists():
        return dict(state='missing', ready=False, path=str(path), indexed_movies=0,
                    index_version=None, size_bytes=0, updated_at=None)
    stat = path.stat()
    try:
        payload = _load(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, EOFError):
        return dict(state='invalid', ready=False, path=str(path), indexed_movies=0,
                    index_version=None, size_bytes=stat.st_size, updated_at=stat.st_mtime)
    if not isinstance(payload, dict) or payload.get('format') != FORMAT:
        return dict(state='invalid', ready=False, path=str(path), indexed_movies=0,
                    index_version=None, size_bytes=stat.st_size, updated_at=stat.st_mtime)
    index_version = payload.get('version')
    ready = version != 'uninitialized' and index_version == version
    return dict(
        state='ready' if ready else 'stale',
        ready=ready,
        path=str(path),
        indexed_movies=len(payload.get('movies') or []),
        index_version=index_version,
        size_bytes=stat.st_size,
        updated_at=stat.st_mtime,
    )


def _build_lookup(docs):
    by_id = {}
    postings = defaultdict(list)
    for idx, doc in enumerate(docs):
        by_id[doc['id']] = idx
        for token, val in doc['vector'].items():
            postings[token].append((idx, val))
    return by_id, dict(postings)


def _lookup(docs):
    if len(docs) < 200:
        return _build_lookup(docs)
    key = id(docs)
    with _LOOKUP_LOCK:
        cached = _LOOKUP_CACHE.get(key)
        if cached and cached[0] is docs:
            _LOOKUP_CACHE.move_to_end(key)
            return cached[1], cached[2]
    by_id, postings = _build_lookup(docs)
    with _LOOKUP_LOCK:
        _LOOKUP_CACHE[key] = (docs, by_id, postings)
        while len(_LOOKUP_CACHE) > 2:
            _LOOKUP_CACHE.popitem(last=False)
    return by_id, postings


def recommend(docs, movie_id, limit=20, weights=None):
    w = normalize_weights(weights)
    by_id, postings = _lookup(docs)
    selected_idx = by_id.get(movie_id)
    if selected_idx is None:
        raise ValueError('Choose a movie from the catalog.')
    selected = docs[selected_idx]
    vector = selected['vector']
    present_groups = selected.get('groups') or sorted({t.split(':', 1)[0] for t in vector})
    denom = sum(w.get(g, 0.0) for g in present_groups)
    if denom <= 0:
        return selected, []
    dot_by_idx = defaultdict(float)
    shared_by_idx = defaultdict(list)
    for token, s_val in vector.items():
        group = token.split(':', 1)[0]
        weight = w.get(group, 0.0)
        if weight <= 0:
            continue
        for idx, d_val in postings.get(token, ()):
            if idx == selected_idx:
                continue
            contrib = weight * s_val * d_val
            dot_by_idx[idx] += contrib
            shared_by_idx[idx].append((contrib, token))
    results = []
    for idx, raw_score in dot_by_idx.items():
        if raw_score <= 0:
            continue
        doc = docs[idx]
        shared_tokens = [tok for _, tok in sorted(shared_by_idx[idx], key=lambda item: (-item[0], item[1]))]
        results.append(dict(id=doc['id'], title=doc['title'], score=min(1.0, raw_score / denom),
                            shared=shared_tokens))
    results.sort(key=lambda item: (-item['score'], item['title'].casefold(), item['id']))
    return selected, results[:limit]
