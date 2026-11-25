"""Explicitly closed SQLite transactions and source-aware catalog queries."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = str(BASE_DIR / 'movies.db')
SCHEMA_VERSION = '5'
SOURCES = {'movies': 'The Movies Dataset', 'tmdb': 'TMDB 5000', 'tmdb_api': 'TMDB Live API', 'demo': 'Demo', 'manual': 'Manual entries'}
GEMS = dict(min_rating=7.4, min_votes=50, max_votes=4500, max_budget=35_000_000)
CATALOG_TABLES = ['film_media','film_genres','film_directors','cast_roles','film_values','catalog_genres','people','films','catalog_meta']
MEDIA_FIELDS = ('overview', 'tagline', 'release_date', 'runtime', 'imdb_id', 'poster_path', 'backdrop_path', 'homepage', 'trailer_key')

@contextmanager
def connection(db_path=DB_PATH):
    conn = sqlite3.connect(str(db_path), timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

get_connection = connection

def init_db(db_path=DB_PATH):
    with connection(db_path) as c:
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_meta'").fetchone():
            if version(c)!='uninitialized' and schema_version(c)!=SCHEMA_VERSION:
                raise ValueError('Older catalog schema: run src/ingest_data.py rebuild --dataset both --confirm.')
        c.executescript((BASE_DIR / 'schema.sql').read_text())

def version(c):
    r = c.execute("SELECT value FROM catalog_meta WHERE key='version'").fetchone()
    return r[0] if r else 'uninitialized'

def schema_version(c):
    row=c.execute("SELECT value FROM catalog_meta WHERE key='schema_version'").fetchone()
    return row[0] if row else None


def bump_version(c):
    c.execute("INSERT INTO catalog_meta VALUES('version',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (uuid.uuid4().hex,))

def dictionaries(rows):
    return [dict(r) for r in rows]

def genres(c):
    return dictionaries(c.execute('SELECT * FROM catalog_genres ORDER BY name'))

def cast_preview(c,movie_id,source):
    """Prefer the selected source's credit order, with each performer shown once."""
    rows=c.execute("""SELECT p.id,p.name FROM cast_roles cr JOIN people p ON p.id=cr.actor_id
        WHERE cr.movie_id=?
        ORDER BY (cr.source=?) DESC,
                 CASE cr.source WHEN 'manual' THEN 1 WHEN 'tmdb_api' THEN 2 WHEN 'movies' THEN 3 WHEN 'tmdb' THEN 4 ELSE 5 END,
                 cr.source,cr.credit_order,p.id""",(movie_id,source))
    seen=set();out=[]
    for row in rows:
        if row['id'] not in seen:
            seen.add(row['id']);out.append(dict(row))
            if len(out)==3:break
    return out


def director_preview(c,movie_id,source):
    """Prefer the selected source's director credits, with each director shown once."""
    rows=c.execute("""SELECT p.id,p.name FROM film_directors fd JOIN people p ON p.id=fd.director_id
        WHERE fd.movie_id=?
        ORDER BY (fd.source=?) DESC,
                 CASE fd.source WHEN 'manual' THEN 1 WHEN 'tmdb_api' THEN 2 WHEN 'movies' THEN 3 WHEN 'tmdb' THEN 4 ELSE 5 END,
                 fd.source,p.name,p.id""",(movie_id,source))
    seen=set();out=[]
    for row in rows:
        if row['id'] not in seen:
            seen.add(row['id']);out.append(dict(row))
    return out


def suggestions(c, text, kind=None):
    if not text.strip():
        return []
    term = text.strip()
    if kind == 'director':
        return dictionaries(c.execute('''SELECT p.id,p.name,COUNT(DISTINCT fd.movie_id) movie_count
            FROM people p JOIN film_directors fd ON fd.director_id=p.id
            WHERE p.name LIKE ?
            GROUP BY p.id ORDER BY (p.name LIKE ?) DESC,p.name,p.id LIMIT 20''',
            ('%'+term+'%', term+'%')))
    # Prefix lookups use indexed names, substring matches remain supported.
    return dictionaries(c.execute('''SELECT p.id,p.name,
        (SELECT COUNT(*) FROM (
            SELECT movie_id FROM cast_roles cr WHERE cr.actor_id=p.id
            UNION
            SELECT movie_id FROM film_directors fd WHERE fd.director_id=p.id
        )) movie_count
        FROM people p
        WHERE p.name LIKE ?
        ORDER BY (p.name LIKE ?) DESC,p.name,p.id LIMIT 20''',
        ('%'+term+'%', term+'%')))

# Ambiguous rows within one source remain visible for comparison, but do not
# supply numerical values to filters, summaries or financial calculations.
METRICS = """WITH chosen AS (
 SELECT movie_id,source,MIN(title) title,COUNT(*) variants,
 CASE WHEN COUNT(*)=1 THEN MIN(budget) END budget,
 CASE WHEN COUNT(*)=1 THEN MIN(revenue) END revenue,
 CASE WHEN COUNT(*)=1 THEN MIN(vote_average) END vote_average,
 CASE WHEN COUNT(*)=1 THEN MIN(vote_count) END vote_count
 FROM film_values WHERE source=:source GROUP BY movie_id,source
), metrics AS (
 SELECT f.id,f.title display_title,m.title,m.budget,m.revenue,m.vote_average,m.vote_count,m.variants,
 CASE WHEN m.budget>0 AND m.revenue>0 THEN m.revenue-m.budget END net_profit,
 CASE WHEN m.budget>0 AND m.revenue>0 THEN 100.0*(m.revenue-m.budget)/m.budget END roi_percent
 FROM films f LEFT JOIN chosen m ON f.id=m.movie_id
) """

# Combined mode selects one coherent source record per movie (never mixing fields across sources).
COMBINED_METRICS = """WITH per_source AS (
 SELECT movie_id,source,MIN(title) title,COUNT(*) variants,
 CASE WHEN COUNT(*)=1 THEN MIN(budget) END budget,
 CASE WHEN COUNT(*)=1 THEN MIN(revenue) END revenue,
 CASE WHEN COUNT(*)=1 THEN MIN(vote_average) END vote_average,
 CASE WHEN COUNT(*)=1 THEN MIN(vote_count) END vote_count,
 CASE source WHEN 'manual' THEN 1 WHEN 'tmdb_api' THEN 2 WHEN 'movies' THEN 3 WHEN 'tmdb' THEN 4 ELSE 5 END priority
 FROM film_values GROUP BY movie_id,source
), ranked AS (
 SELECT *, ROW_NUMBER() OVER (PARTITION BY movie_id ORDER BY (variants=1) DESC, priority, source) rn
 FROM per_source
), chosen AS (
 SELECT movie_id,source,title,variants,budget,revenue,vote_average,vote_count
 FROM ranked WHERE rn=1
), metrics AS (
 SELECT f.id,f.title display_title,m.title,m.budget,m.revenue,m.vote_average,m.vote_count,m.variants,
 CASE WHEN m.budget>0 AND m.revenue>0 THEN m.revenue-m.budget END net_profit,
 CASE WHEN m.budget>0 AND m.revenue>0 THEN 100.0*(m.revenue-m.budget)/m.budget END roi_percent
 FROM films f LEFT JOIN chosen m ON f.id=m.movie_id
) """


def metrics_cte(source):
    return COMBINED_METRICS if source == 'both' else METRICS

def query_movies(c, page_type, f):
    p = dict(f)
    conditions = ['1=1']
    if f.get('title'):
        conditions.append('EXISTS(SELECT 1 FROM film_values v WHERE v.movie_id=m.id AND v.title LIKE :title_pattern) OR m.display_title LIKE :title_pattern')
        conditions[-1] = '('+conditions[-1]+')'
        p['title_pattern']='%'+f['title']+'%'
    if f.get('actor') or f.get('actor_id') or f.get('character'):
        cast_conditions=['cr.movie_id=m.id']
        if f.get('actor'):
            cast_conditions.append('EXISTS(SELECT 1 FROM people p WHERE p.id=cr.actor_id AND p.name LIKE :actor_pattern)')
            p['actor_pattern']='%'+f['actor']+'%'
        if f.get('actor_id'):
            cast_conditions.append('cr.actor_id=:actor_id')
        if f.get('character'):
            cast_conditions.append('cr.role LIKE :character_pattern')
            p['character_pattern']='%'+f['character']+'%'
        conditions.append('EXISTS(SELECT 1 FROM cast_roles cr WHERE '+' AND '.join(cast_conditions)+')')
    if f.get('director') or f.get('director_id'):
        dir_conditions = ['fd.movie_id=m.id']
        if f.get('director'):
            dir_conditions.append('EXISTS(SELECT 1 FROM people p WHERE p.id=fd.director_id AND p.name LIKE :director_pattern)')
            p['director_pattern'] = '%' + f['director'] + '%'
        if f.get('director_id'):
            dir_conditions.append('fd.director_id=:director_id')
        conditions.append('EXISTS(SELECT 1 FROM film_directors fd WHERE ' + ' AND '.join(dir_conditions) + ')')
    if f.get('genre_id'):
        conditions.append('EXISTS(SELECT 1 FROM film_genres g WHERE g.movie_id=m.id AND g.genre_id=:genre_id)')
    numeric = page_type in ('gems','bombs') or any(f.get(k) is not None for k in ('min_rating','max_rating','min_budget'))
    if numeric:
        conditions.append('m.variants=1')
    for key,col,op in [('min_rating','vote_average','>='),('max_rating','vote_average','<='),('min_budget','budget','>=')]:
        if f.get(key) is not None:
            conditions.append(f'm.{col}{op}:{key}')
    if page_type=='gems':
        conditions += ['m.vote_count BETWEEN :min_votes AND :max_votes','m.budget>0']
        if f.get('max_budget') is not None:
            conditions.append('m.budget<=:max_budget')
    if page_type=='bombs':
        conditions += ['m.budget>0','m.revenue>0','m.revenue<m.budget']
    sorts={'rating':'m.vote_average','title':'COALESCE(m.title,m.display_title) COLLATE NOCASE',
           'budget':'m.budget','revenue':'m.revenue','votes':'m.vote_count','revenue_minus_budget':'m.net_profit',
           'shortfall':'(-m.net_profit)','roi':'m.roi_percent','gem_score':'gem_score'}
    direction={'asc':'ASC','desc':'DESC'}[f['sort_order']]
    where=' AND '.join(conditions)
    cte=metrics_cte(f['source'])
    base=cte+' SELECT {select} FROM metrics m WHERE '+where
    counts=dict(c.execute(base.format(select='''COUNT(*) total,
        COALESCE(SUM(CASE WHEN m.net_profit<0 THEN -m.net_profit ELSE 0 END),0) total_shortfall,
        AVG(m.roi_percent) avg_roi,AVG(m.vote_average) average_rating,
        AVG(NULLIF(m.budget,0)) average_budget,SUM(NULLIF(m.revenue,0)) total_revenue'''),p).fetchone())
    excluded=dict(c.execute(cte+'''SELECT SUM(variants IS NULL) missing_source,SUM(variants>1) ambiguous FROM metrics''',p).fetchone())
    size=50 if page_type=='index' else 25
    p.update(limit=size,offset=(f['page']-1)*size)
    gem='m.vote_average*(1.0+(1.0-CAST(m.vote_count AS REAL)/(:max_votes+1))*0.25)' if page_type=='gems' else 'NULL'
    select=f'm.*, {gem} gem_score'
    sql=base.format(select=select)+' ORDER BY '+sorts[f['sort_by']]+' '+direction+' NULLS LAST,m.id LIMIT :limit OFFSET :offset'
    rows=dictionaries(c.execute(sql,p))
    for r in rows:
        r['sources']=dictionaries(c.execute('SELECT source,title,budget,revenue,vote_average,vote_count FROM film_values WHERE movie_id=? ORDER BY source,id',(r['id'],)))
        r['genres']=dictionaries(c.execute('''SELECT gt.id,gt.name FROM film_genres g JOIN catalog_genres gt ON gt.id=g.genre_id
            WHERE g.movie_id=? GROUP BY gt.id ORDER BY gt.name,gt.id''',(r['id'],)))
        r['cast_preview']=cast_preview(c,r['id'],f['source'])
        r['directors']=director_preview(c,r['id'],f['source'])
    return dict(rows=rows,total=counts['total'],summary=counts,excluded=excluded,size=size,sql=sql)

def stats(c, source):
    counts={name:c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
            for name,table in [('movies','films'),('actors','people'),('roles','cast_roles'),('genres','catalog_genres')]}
    counts['directors']=c.execute('SELECT COUNT(DISTINCT director_id) FROM film_directors').fetchone()[0]
    cte=metrics_cte(source)
    counts['gems']=c.execute(cte+'''SELECT COUNT(*) FROM metrics WHERE variants=1 AND vote_average>=7.4 AND vote_count BETWEEN 50 AND 4500 AND budget>0 AND budget<=35000000''',{'source':source}).fetchone()[0]
    counts['bombs']=c.execute(cte+'''SELECT COUNT(*) FROM metrics WHERE variants=1 AND budget>=10000000 AND revenue>0 AND revenue<budget''',{'source':source}).fetchone()[0]
    return counts

def movie_detail(c, movie_id):
    row=c.execute('SELECT * FROM films WHERE id=?',(movie_id,)).fetchone()
    if not row:return None
    d=dict(row)
    media=c.execute('SELECT * FROM film_media WHERE movie_id=?',(movie_id,)).fetchone()
    d['media']=dict(media) if media else {}
    d['values']=dictionaries(c.execute('SELECT * FROM film_values WHERE movie_id=? ORDER BY source,id',(movie_id,)))
    d['cast']=dictionaries(c.execute("""SELECT cr.*,p.name FROM cast_roles cr JOIN people p ON p.id=cr.actor_id
        WHERE movie_id=? ORDER BY cr.source,cr.credit_order,p.id""",(movie_id,)))
    d['directors']=dictionaries(c.execute("""SELECT fd.*,p.name FROM film_directors fd JOIN people p ON p.id=fd.director_id
        WHERE movie_id=? ORDER BY fd.source,p.name,p.id""",(movie_id,)))
    d['genres']=dictionaries(c.execute('SELECT g.*,gt.name FROM film_genres g JOIN catalog_genres gt ON g.genre_id=gt.id WHERE movie_id=? ORDER BY gt.name',(movie_id,)))
    return d

def difference_rows(c, f):
    fields = ['title', 'budget', 'revenue', 'vote_average', 'vote_count']
    expressions = {x: f'(COUNT(DISTINCT v.{x})>1 OR (COUNT(v.{x})>0 AND COUNT(v.{x})<COUNT(*)))' for x in fields}
    grouped = """SELECT f.id,f.title,""" + ','.join(expressions[x]+' AS '+x+'_diff' for x in fields) + """
        FROM films f JOIN film_values v ON v.movie_id=f.id WHERE
        EXISTS(SELECT 1 FROM film_values q WHERE q.movie_id=f.id AND q.title LIKE :title)
        GROUP BY f.id"""
    predicate = ' OR '.join(x+'_diff' for x in (fields if not f.get('field') else [f['field']]))
    sql = 'SELECT * FROM (' + grouped + ') WHERE ' + predicate
    substantive = '(title_diff OR budget_diff OR revenue_diff OR vote_average_diff)'
    p = {'title': '%'+f.get('title','')+'%', 'offset': (f['page']-1)*25}
    summary = dict(c.execute('SELECT COUNT(*) AS matches, COALESCE(SUM('+substantive+'),0) AS substantive, '
        'COALESCE(SUM(vote_count_diff AND NOT '+substantive+'),0) AS votes_only, '+
        ','.join('COALESCE(SUM('+x+'_diff),0) AS '+x for x in fields)+' FROM ('+sql+')', p).fetchone())
    rows = dictionaries(c.execute(sql+' ORDER BY title COLLATE NOCASE,id LIMIT 25 OFFSET :offset', p))
    for r in rows:
        r['sources'] = dictionaries(c.execute('SELECT * FROM film_values WHERE movie_id=? ORDER BY source,id', (r['id'],)))
        r['differing'] = [x for x in fields if r[x+'_diff']]
    return dict(rows=rows,total=summary['matches'],size=25,sql=sql,summary=summary)


def _upsert_manual_media(c, mid, media, replace_all=False):
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    has_any = any(media.get(k) is not None for k in MEDIA_FIELDS)
    if not has_any:
        if replace_all:
            c.execute('DELETE FROM film_media WHERE movie_id=?', (mid,))
        return
    if replace_all:
        sql = '''INSERT INTO film_media(
                    movie_id, overview, tagline, release_date, runtime,
                    imdb_id, poster_path, backdrop_path, homepage, trailer_key, media_source, updated_at
                 ) VALUES(?,?,?,?,?,?,?,?,?,?,'manual',?)
                 ON CONFLICT(movie_id) DO UPDATE SET
                    overview=excluded.overview,
                    tagline=excluded.tagline,
                    release_date=excluded.release_date,
                    runtime=excluded.runtime,
                    imdb_id=excluded.imdb_id,
                    poster_path=excluded.poster_path,
                    backdrop_path=excluded.backdrop_path,
                    homepage=excluded.homepage,
                    trailer_key=excluded.trailer_key,
                    media_source='manual',
                    updated_at=excluded.updated_at'''
    else:
        sql = '''INSERT INTO film_media(
                    movie_id, overview, tagline, release_date, runtime,
                    imdb_id, poster_path, backdrop_path, homepage, trailer_key, media_source, updated_at
                 ) VALUES(?,?,?,?,?,?,?,?,?,?,'manual',?)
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
    c.execute(sql, (mid, *(media.get(k) for k in MEDIA_FIELDS), now))


def _insert_manual_people_and_genres(c, mid, entry):
    c.executemany("INSERT OR IGNORE INTO film_genres(movie_id,genre_id,source) VALUES(?,?,'manual')", [(mid, gid) for gid in entry['genre_ids']])
    for index, actor in enumerate(entry['cast']):
        aid = actor['actor_id']
        if aid is None:
            aid = min(0, c.execute('SELECT COALESCE(MIN(id),0) FROM people').fetchone()[0]) - 1
            c.execute('INSERT INTO people(id,name) VALUES(?,?)', (aid, actor['name']))
        c.execute("INSERT OR IGNORE INTO cast_roles VALUES(?,?,?,'manual',?)", (mid, aid, actor['role'], index))
    for director in entry.get('directors', []):
        did = director['director_id']
        if did is None:
            did = min(0, c.execute('SELECT COALESCE(MIN(id),0) FROM people').fetchone()[0]) - 1
            c.execute('INSERT INTO people(id,name) VALUES(?,?)', (did, director['name']))
        c.execute("INSERT OR IGNORE INTO film_directors VALUES(?,?,'manual')", (mid, did))


def add_manual_entry(c, entry):
    """Call under BEGIN IMMEDIATE so locally allocated IDs cannot collide."""
    mid = entry['movie_id']
    is_new_movie = mid is None
    values = entry['values']
    if is_new_movie:
        mid = min(0, c.execute('SELECT COALESCE(MIN(id),0) FROM films').fetchone()[0]) - 1
        c.execute('INSERT INTO films(id,title) VALUES(?,?)', (mid, values['title']))
    c.execute('''INSERT INTO film_values(movie_id,source,title,budget,revenue,vote_average,vote_count,signature)
        VALUES(?,'manual',?,?,?,?,?,?)''', (mid, values['title'], values['budget'], values['revenue'],
        values['vote_average'], values['vote_count'], json.dumps(values, sort_keys=True)))
    _insert_manual_people_and_genres(c, mid, entry)
    _upsert_manual_media(c, mid, entry.get('media', {}), replace_all=is_new_movie)
    bump_version(c)
    return mid


def save_manual_edit(c, entry):
    """Update an existing movie's title, media, genres, cast, directors, and manual values."""
    mid = entry['movie_id']
    values = entry['values']
    c.execute('UPDATE films SET title=? WHERE id=?', (values['title'], mid))
    c.execute("DELETE FROM film_values WHERE movie_id=? AND source='manual'", (mid,))
    c.execute('''INSERT INTO film_values(movie_id,source,title,budget,revenue,vote_average,vote_count,signature)
        VALUES(?,'manual',?,?,?,?,?,?)''', (mid, values['title'], values['budget'], values['revenue'],
        values['vote_average'], values['vote_count'], json.dumps(values, sort_keys=True)))
    c.execute('DELETE FROM film_genres WHERE movie_id=?', (mid,))
    c.execute('DELETE FROM cast_roles WHERE movie_id=?', (mid,))
    c.execute('DELETE FROM film_directors WHERE movie_id=?', (mid,))
    _insert_manual_people_and_genres(c, mid, entry)
    _upsert_manual_media(c, mid, entry.get('media', {}), replace_all=True)
    bump_version(c)
    return mid


def delete_movie(c, movie_id):
    """Permanently delete a movie and all cascading child records."""
    row = c.execute('SELECT id, title FROM films WHERE id=?', (movie_id,)).fetchone()
    if not row:
        return None
    c.execute('DELETE FROM films WHERE id=?', (movie_id,))
    bump_version(c)
    return dict(row)


def manual_movie_suggestions(c, query):
    term = query.strip()[:200]
    if len(term) < 2:
        return []
    rows = dictionaries(c.execute(
        '''SELECT f.id, f.title, fm.release_date,
                  COALESCE(MAX(fv.vote_count), 0) AS votes,
                  MAX(CASE WHEN fv.source = 'manual' THEN 1 ELSE 0 END) AS has_manual
           FROM films f
           LEFT JOIN film_media fm ON fm.movie_id = f.id
           LEFT JOIN film_values fv ON fv.movie_id = f.id
           WHERE instr(lower(f.title), lower(?)) > 0
           GROUP BY f.id
           ORDER BY (instr(lower(f.title), lower(?)) = 1) DESC, votes DESC, f.title COLLATE NOCASE, f.id
           LIMIT 15''',
        (term, term),
    ))
    if rows:
        placeholders = ','.join('?' for _ in rows)
        genre_map = {}
        for row in c.execute(
            f'''SELECT DISTINCT fg.movie_id, cg.name
                FROM film_genres fg
                JOIN catalog_genres cg ON cg.id = fg.genre_id
                WHERE fg.movie_id IN ({placeholders})
                ORDER BY cg.name''',
            [item['id'] for item in rows],
        ):
            genre_map.setdefault(row['movie_id'], []).append(row['name'])
        for item in rows:
            item['genres'] = genre_map.get(item['id'], [])[:3]
            item['has_manual'] = bool(item['has_manual'])
    return rows


def manual_movie_payload(c, movie_id):
    """Collect all editable properties for a movie across tables."""
    film = c.execute('SELECT id, title FROM films WHERE id=?', (movie_id,)).fetchone()
    if not film:
        return None
    values_rows = dictionaries(c.execute(
        '''SELECT source, title, budget, revenue, vote_average, vote_count
           FROM film_values WHERE movie_id=?
           ORDER BY CASE source WHEN 'manual' THEN 1 WHEN 'tmdb_api' THEN 2 WHEN 'movies' THEN 3 WHEN 'tmdb' THEN 4 ELSE 5 END, id''',
        (movie_id,),
    ))
    metrics = {'title': film['title'], 'budget': None, 'revenue': None, 'vote_average': None, 'vote_count': None}
    manual_row = next((r for r in values_rows if r['source'] == 'manual'), None)
    if manual_row and manual_row.get('title'):
        metrics['title'] = manual_row['title']
    for key in ('budget', 'revenue', 'vote_average', 'vote_count'):
        for row in values_rows:
            if row.get(key) is not None:
                metrics[key] = row[key]
                break

    media_row = c.execute(
        '''SELECT overview, tagline, release_date, runtime, imdb_id, poster_path, backdrop_path, homepage, trailer_key, media_source
           FROM film_media WHERE movie_id=?''',
        (movie_id,),
    ).fetchone()
    media = {k: (media_row[k] if media_row else None) for k in MEDIA_FIELDS}
    media_source = media_row['media_source'] if media_row else None

    genre_ids = [r[0] for r in c.execute('SELECT DISTINCT genre_id FROM film_genres WHERE movie_id=? ORDER BY genre_id', (movie_id,))]

    cast_rows = c.execute(
        '''SELECT cr.actor_id, p.name AS actor_name, cr.role, cr.source, cr.credit_order
           FROM cast_roles cr JOIN people p ON p.id=cr.actor_id
           WHERE cr.movie_id=?
           ORDER BY CASE cr.source WHEN 'manual' THEN 1 WHEN 'tmdb_api' THEN 2 WHEN 'movies' THEN 3 WHEN 'tmdb' THEN 4 ELSE 5 END,
                    cr.source, cr.credit_order, p.id''',
        (movie_id,),
    ).fetchall()
    has_manual_cast = any(r['source'] == 'manual' for r in cast_rows)
    seen_cast = set()
    cast = []
    for r in cast_rows:
        if has_manual_cast and r['source'] != 'manual':
            continue
        key = (r['actor_id'], r['role'])
        if key in seen_cast:
            continue
        seen_cast.add(key)
        cast.append({'actor_id': r['actor_id'], 'actor_name': r['actor_name'], 'role': r['role']})

    dir_rows = c.execute(
        '''SELECT fd.director_id, p.name AS director_name, fd.source
           FROM film_directors fd JOIN people p ON p.id=fd.director_id
           WHERE fd.movie_id=?
           ORDER BY CASE fd.source WHEN 'manual' THEN 1 WHEN 'tmdb_api' THEN 2 WHEN 'movies' THEN 3 WHEN 'tmdb' THEN 4 ELSE 5 END,
                    p.name, p.id''',
        (movie_id,),
    ).fetchall()
    has_manual_dirs = any(r['source'] == 'manual' for r in dir_rows)
    seen_dirs = set()
    directors = []
    for r in dir_rows:
        if has_manual_dirs and r['source'] != 'manual':
            continue
        if r['director_id'] in seen_dirs:
            continue
        seen_dirs.add(r['director_id'])
        directors.append({'director_id': r['director_id'], 'director_name': r['director_name']})

    sources = [SOURCES.get(s, s) for s in dict.fromkeys(r['source'] for r in values_rows)]
    return {
        'id': film['id'],
        'title': metrics['title'],
        'budget': metrics['budget'],
        'revenue': metrics['revenue'],
        'vote_average': metrics['vote_average'],
        'vote_count': metrics['vote_count'],
        'media': media,
        'media_source': media_source,
        'genre_ids': genre_ids,
        'cast': cast,
        'directors': directors,
        'sources': sources,
        'has_manual': manual_row is not None,
    }


def person_names(c, raw_ids):
    ids = []
    for raw in raw_ids:
        try:
            n = int(str(raw).strip())
            if abs(n) <= 9223372036854775807:
                ids.append(n)
        except (TypeError, ValueError):
            pass
    if not ids:
        return {}
    unique_ids = sorted(set(ids))
    placeholders = ','.join('?' for _ in unique_ids)
    return dict(c.execute(f'SELECT id, name FROM people WHERE id IN ({placeholders})', unique_ids))
