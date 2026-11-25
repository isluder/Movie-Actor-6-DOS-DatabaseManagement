"""Shared validation for HTML requests and JSON endpoints."""
from datetime import datetime
import math
import re
from urllib.parse import urlparse
try:
    from . import database as db
except ImportError:
    import database as db

class ValidationError(ValueError):
    def __init__(self,errors):
        self.errors=errors
        super().__init__('; '.join(f'{k}: {v}' for k,v in errors.items()))

SORT_FIELDS={
 'index':('rating','title','budget','revenue','votes','revenue_minus_budget'),
 'gems':('gem_score','rating','votes','roi'),
 'bombs':('shortfall','roi','rating','budget'),
}
SORT_LABELS={'rating':'Rating','title':'Movie title','budget':'Production budget','revenue':'Box-office revenue',
             'votes':'Vote count','revenue_minus_budget':'Revenue minus production budget','gem_score':'Gem score',
             'shortfall':'Production-budget shortfall','roi':'Revenue minus budget (% of budget)'}
# Accept existing bookmarked URLs without a migration.
LEGACY_SORTS={
 'vote_average_desc':('rating','desc'),'vote_average_asc':('rating','asc'),
 'title_asc':('title','asc'),'budget_desc':('budget','desc'),'revenue_desc':('revenue','desc'),
 'vote_count_desc':('votes','desc'),'profit_desc':('revenue_minus_budget','desc'),
 'profit_asc':('revenue_minus_budget','asc'),'net_loss_desc':('shortfall','desc'),
 'roi_asc':('roi','asc'),'rating_desc':('rating','desc'),'votes_asc':('votes','asc'),
 'roi_desc':('roi','desc'),'gem_score_desc':('gem_score','desc'),
}

def numeric(raw,key,errors,integer=False,minimum=0,maximum=None,default=None):
    val=raw.get(key,'')
    if val is None or str(val).strip()=='':return default
    try:
        n=float(val)
        if not math.isfinite(n):raise ValueError()
        if integer:
            # IDs/money must not be silently rounded through a float.
            s=str(val).strip()
            if not s.lstrip('-').isdigit():raise ValueError()
            n=int(s)
        if n<minimum or (maximum is not None and n>maximum) or (integer and n>9223372036854775807):raise ValueError()
        return n
    except (ValueError,TypeError,OverflowError):
        errors[key]=f'Enter a {"whole " if integer else ""}number from {minimum}'+(f' to {maximum}' if maximum is not None else ' or greater')+'.'
        return default

def query(raw,page_type,c):
    errors={};f={}
    for key in ('title','actor','character','director'):
        f[key]=str(raw.get(key,'')).strip()[:300]
    f['source']=raw.get('source','both')
    allowed=('both',*db.SOURCES)
    if f['source'] not in allowed:errors['source']='Choose an available data source.'
    f['page']=numeric(raw,'page',errors,True,1,1_000_000,1)
    f['actor_id']=numeric(raw,'actor_id',errors,True,-9223372036854775807)
    f['director_id']=numeric(raw,'director_id',errors,True,-9223372036854775807)
    f['genre_id']=numeric(raw,'genre_id',errors,True,1)
    for key,table in [('actor_id','people'),('director_id','people'),('genre_id','catalog_genres')]:
        if f[key] is not None and not c.execute(f'SELECT 1 FROM {table} WHERE id=?',(f[key],)).fetchone():errors[key]='This selection is absent from the current catalog.'
    if page_type in SORT_FIELDS:
        field=raw.get('sort_by',SORT_FIELDS[page_type][0])
        field,default_order=LEGACY_SORTS.get(field,(field,'desc')) if isinstance(field,str) else (None,'desc')
        f['sort_by']=field
        f['sort_order']=raw.get('sort_order',default_order)
        if field not in SORT_FIELDS[page_type]:errors['sort_by']='Choose a listed sort field.'
        if f['sort_order'] not in ('asc','desc'):errors['sort_order']='Choose ascending or descending.'
    if page_type in ('index','gems','bombs'):
        f['min_rating']=numeric(raw,'min_rating',errors,maximum=10,default=7.4 if page_type=='gems' else None)
        f['max_rating']=numeric(raw,'max_rating',errors,maximum=10)
        f['min_budget']=numeric(raw,'min_budget',errors,True,default=10_000_000 if page_type=='bombs' else None)
        if f['min_rating'] is not None and f['max_rating'] is not None and f['min_rating']>f['max_rating']:errors['max_rating']='Maximum rating must be at least the minimum.'
    if page_type=='gems':
        f['min_votes']=numeric(raw,'min_votes',errors,True,default=50)
        f['max_votes']=numeric(raw,'max_votes',errors,True,default=4500)
        f['max_budget']=numeric(raw,'max_budget',errors,True,default=35_000_000 if 'max_budget' not in raw else None)
        if f['min_votes']>f['max_votes']:errors['max_votes']='Maximum votes must be at least the minimum.'
    if page_type=='differences':
        f['field']=raw.get('field','')
        if f['field'] not in ('','title','budget','revenue','vote_average','vote_count'):errors['field']='Choose a listed field.'
    if page_type=='degrees':
        for key in ('start','end'):
            f[key]=numeric(raw,key,errors,True,-9223372036854775807)
            if f[key] is not None and not c.execute('SELECT 1 FROM people WHERE id=?',(f[key],)).fetchone():errors[key]='Person is absent from the current catalog. Choose another actor or director.'
        f['depth']=numeric(raw,'depth',errors,True,0,3,0)
        f['network']=raw.get('network','all')
        if f['network'] not in ('all','cast','director'):errors['network']='Choose a listed connection network.'
    if errors:raise ValidationError(errors)
    return f


def _clean_image_path(raw, key, errors):
    val = str(raw.get(key, '') or '').strip()
    if not val:
        return None
    tmdb_prefix = re.match(r'^https?://image\.tmdb\.org/t/p/[^/]+(/[^\s]+)$', val, re.IGNORECASE)
    if tmdb_prefix:
        val = tmdb_prefix.group(1)
    if not re.fullmatch(r'/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)', val, re.IGNORECASE) or len(val) > 300:
        errors[key] = 'Enter a TMDB image path like /poster.jpg (jpg, jpeg, png, or webp).'
        return None
    return val


def _clean_trailer_key(raw, errors):
    val = str(raw.get('trailer_key', '') or '').strip()
    if not val:
        return None
    if val.startswith(('http://', 'https://')):
        parsed = urlparse(val)
        host = (parsed.netloc or '').lower()
        if 'youtu.be' in host:
            val = parsed.path.lstrip('/').split('/')[0]
        elif 'youtube.com' in host:
            if parsed.path.startswith('/embed/'):
                val = parsed.path.split('/embed/', 1)[1].split('/')[0]
            else:
                from urllib.parse import parse_qs
                val = (parse_qs(parsed.query).get('v') or [''])[0]
    if not re.fullmatch(r'[A-Za-z0-9_-]{6,20}', val):
        errors['trailer_key'] = 'Enter a YouTube video key (6–20 characters, e.g. dQw4w9WgXcQ).'
        return None
    return val


def manual_entry(raw, c):
    """Validate a movie and its optional media, cast, directors, and genres before any writes occur."""
    errors = {}
    mode = str(raw.get('entry_mode', 'create') or 'create').strip()
    if mode not in ('create', 'edit'):
        errors['entry_mode'] = 'Choose create or edit mode.'
    title = str(raw.get('title', '')).strip()
    if not 1 <= len(title) <= 300:
        errors['title'] = 'Enter a movie title of 1–300 characters.'
    movie_id = numeric(raw, 'movie_id', errors, True, -9223372036854775807)
    if mode == 'edit':
        if movie_id is None:
            if 'movie_id' not in errors:
                errors['movie_id'] = 'Enter or load an existing movie ID to save edits.'
        elif not c.execute('SELECT 1 FROM films WHERE id=?', (movie_id,)).fetchone():
            errors['movie_id'] = 'Choose an existing movie ID to edit.'
    elif movie_id is not None:
        if not c.execute('SELECT 1 FROM films WHERE id=?', (movie_id,)).fetchone():
            errors['movie_id'] = 'Choose an existing movie ID, or leave this blank to create a movie.'
        elif c.execute("SELECT 1 FROM film_values WHERE movie_id=? AND source='manual'", (movie_id,)).fetchone():
            errors['movie_id'] = 'This movie already has a manual entry. Load it to edit.'
    values = {'title': title}
    for key in ('budget', 'revenue', 'vote_count'):
        values[key] = numeric(raw, key, errors, True)
    values['vote_average'] = numeric(raw, 'vote_average', errors, maximum=10)

    overview = str(raw.get('overview', '') or '').strip()
    if len(overview) > 5000:
        errors['overview'] = 'Enter a plot overview of at most 5,000 characters.'
    tagline = str(raw.get('tagline', '') or '').strip()
    if len(tagline) > 500:
        errors['tagline'] = 'Enter a tagline of at most 500 characters.'
    release_date = str(raw.get('release_date', '') or '').strip()
    if release_date:
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', release_date):
                raise ValueError()
            datetime.strptime(release_date, '%Y-%m-%d')
        except ValueError:
            errors['release_date'] = 'Enter a valid release date in YYYY-MM-DD format.'
    runtime = numeric(raw, 'runtime', errors, True, 0, 10000)
    imdb_id = str(raw.get('imdb_id', '') or '').strip()
    if imdb_id and not re.fullmatch(r'tt\d{5,12}', imdb_id):
        errors['imdb_id'] = 'Enter a valid IMDb ID like tt0114709.'
    poster_path = _clean_image_path(raw, 'poster_path', errors)
    backdrop_path = _clean_image_path(raw, 'backdrop_path', errors)
    homepage = str(raw.get('homepage', '') or '').strip()
    if homepage:
        parsed = urlparse(homepage)
        if len(homepage) > 500 or any(ch.isspace() for ch in homepage) or parsed.scheme not in ('http', 'https') or not parsed.netloc:
            errors['homepage'] = 'Enter a valid http:// or https:// URL (up to 500 characters).'
    trailer_key = _clean_trailer_key(raw, errors)
    media = {
        'overview': overview or None,
        'tagline': tagline or None,
        'release_date': release_date or None,
        'runtime': runtime,
        'imdb_id': imdb_id or None,
        'poster_path': poster_path,
        'backdrop_path': backdrop_path,
        'homepage': homepage or None,
        'trailer_key': trailer_key,
    }

    genre_ids = []
    for value in raw.getlist('genre_ids'):
        gid = numeric({'genre': value}, 'genre', errors, True, 1)
        if gid is None or not c.execute('SELECT 1 FROM catalog_genres WHERE id=?', (gid,)).fetchone():
            errors['genres'] = 'Choose genres from the list.'
        elif gid not in genre_ids:
            genre_ids.append(gid)
    ids, names, roles = (raw.getlist(key) for key in ('actor_id', 'actor_name', 'role'))
    if len(ids) != len(names) or len(ids) != len(roles) or len(ids) > 1000:
        errors['cast'] = 'Use at most 1,000 complete cast rows.'
    cast = []
    for index, (aid, name, role) in enumerate(zip(ids, names, roles), 1):
        aid, name, role = aid.strip(), name.strip(), role.strip()
        if not (aid or name or role):
            continue
        key = f'cast row {index}'
        if bool(aid) == bool(name):
            errors[key] = 'Enter either an existing actor ID or a new actor name.'
            continue
        if len(name) > 300 or len(role) > 1000:
            errors[key] = 'Use at most 300 characters for the actor name and 1,000 for the character.'
            continue
        actor_id = numeric({'actor': aid}, 'actor', errors, True, -9223372036854775807) if aid else None
        if aid and (actor_id is None or not c.execute('SELECT 1 FROM people WHERE id=?', (actor_id,)).fetchone()):
            errors[key] = 'That actor ID is absent from the catalog.'
        cast.append(dict(actor_id=actor_id, name=name, role=role or 'Unknown role'))
    d_ids, d_names = (raw.getlist(key) for key in ('director_id', 'director_name'))
    if len(d_ids) != len(d_names) or len(d_ids) > 100:
        errors['directors'] = 'Use at most 100 complete director rows.'
    directors = []
    for index, (did, name) in enumerate(zip(d_ids, d_names), 1):
        did, name = did.strip(), name.strip()
        if not (did or name):
            continue
        key = f'director row {index}'
        if bool(did) == bool(name):
            errors[key] = 'Enter either an existing director ID or a new director name.'
            continue
        if len(name) > 300:
            errors[key] = 'Use at most 300 characters for the director name.'
            continue
        director_id = numeric({'director': did}, 'director', errors, True, -9223372036854775807) if did else None
        if did and (director_id is None or not c.execute('SELECT 1 FROM people WHERE id=?', (director_id,)).fetchone()):
            errors[key] = 'That director ID is absent from the catalog.'
        directors.append(dict(director_id=director_id, name=name))
    if errors:
        raise ValidationError(errors)
    return dict(entry_mode=mode, movie_id=movie_id, values=values, media=media, genre_ids=genre_ids, cast=cast, directors=directors)


def manual_delete(raw, c):
    """Validate movie ID and exact confirmation phrase before deleting a movie."""
    errors = {}
    movie_id = numeric(raw, 'movie_id', errors, True, -9223372036854775807)
    if movie_id is None:
        if 'movie_id' not in errors:
            errors['movie_id'] = 'Enter or load an existing movie ID to remove.'
    elif not c.execute('SELECT 1 FROM films WHERE id=?', (movie_id,)).fetchone():
        errors['movie_id'] = 'That movie ID is absent from the catalog.'
    if str(raw.get('confirm_delete', '') or '').strip() != 'Yes, I want to remove.':
        errors['confirm_delete'] = 'Type "Yes, I want to remove." exactly to remove this entry.'
    if errors:
        raise ValidationError(errors)
    return movie_id
