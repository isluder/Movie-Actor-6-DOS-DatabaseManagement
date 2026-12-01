"""Source-aware Flask catalog. Importing this module never initializes a database."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import hmac
import secrets
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlencode

import click
from flask import Flask, abort, g, session, jsonify, redirect, render_template, request, url_for, has_request_context, flash
from werkzeug.datastructures import MultiDict
try:
    from . import database as db, graph, validation as valid, features, dashboard, sql_search as sql_tools, similarity, catalog_graph, tmdb_api
    from .ingest_data import run_ingestion, DATA_DIR
except ImportError:
    import database as db
    import graph
    import validation as valid
    import features
    import dashboard
    import sql_search as sql_tools
    import similarity
    import catalog_graph
    import tmdb_api
    from ingest_data import run_ingestion, DATA_DIR

PAGES={page:features.LABELS[key] for page,key in features.PAGE_FEATURES.items()}

def create_app(config=None):
    app=Flask(__name__)
    app.config.from_mapping(DATABASE=db.DB_PATH,DATA_DIR=str(DATA_DIR),SECRET_KEY=os.environ.get('MOVIE_SECRET_KEY') or secrets.token_hex(32),
        FEATURE_CONFIG=os.environ.get('MOVIE_CONFIG_FILE',str(features.DEFAULT_CONFIG)),
        TMDB_ENV_FILE=os.environ.get('TMDB_ENV_FILE',str(tmdb_api.DEFAULT_ENV_PATH)),
        TMDB_CACHE_DIR=None,
        MAX_CONTENT_LENGTH=1024*1024)
    app.config.update(config or {})
    def tmdb_cache_dir():
        return Path(app.config['TMDB_CACHE_DIR']) if app.config.get('TMDB_CACHE_DIR') else tmdb_api.default_cache_dir(app.config['DATA_DIR'])
    app.config['FEATURES']=features.load_features(app.config['FEATURE_CONFIG'],app.config.get('FEATURES'))
    flags=app.config['FEATURES']
    enabled_pages={page:label for page,label in PAGES.items() if flags[features.PAGE_FEATURES[page]]}
    landing_pages=['home',*PAGES,'knowledge_graph','sql_search','manual_entry','settings','setup']
    home_endpoint=next((page for page in landing_pages if flags[features.ENDPOINT_FEATURES[page]]),None)
    # Schema creation is explicit through init-db/rebuild; factory construction is read-only for the database.
    @contextmanager
    def connected():
        with db.connection(app.config['DATABASE']) as c:
            if has_request_context() and request.method=='GET':c.execute('BEGIN')
            yield c

    @app.url_value_preprocessor
    def bound_route_ids(endpoint, values):
        for key,value in (values or {}).items():
            if key in ('movie_id',) and abs(value)>9223372036854775807:abort(404)

    def catalog_unavailable():
        if request.path.startswith('/api/'):
            return jsonify(errors={'catalog':'The movie catalog is unavailable.'}),503
        if flags['setup']:return render_template('setup.html'),503
        return render_template('error.html',message='The movie catalog is unavailable.'),503

    @app.before_request
    def load_context():
        g.ready=False;g.version='uninitialized'
        if request.endpoint in (None,'static'):return
        required=features.ENDPOINT_FEATURES.get(request.endpoint)
        disabled=required and not flags[required]
        if request.path=='/api/neighborhood' and not flags['interactive_graph']:disabled=True
        if request.endpoint=='actors_api' and not any(flags[key] for key in ('movie_search','six_degrees')):disabled=True
        if disabled:
            if request.endpoint=='home' and home_endpoint:return redirect(url_for(home_endpoint))
            if request.path.startswith('/api/'):return jsonify(errors={'feature':'This feature is disabled in the application configuration.'}),404
            abort(404,description='This feature is disabled in the application configuration.')
        if not Path(app.config['DATABASE']).exists():
            if request.endpoint not in ('setup','static','settings'):return catalog_unavailable()
            return
        with connected() as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_meta'").fetchone():
                if request.endpoint not in ('setup','static','settings'):return catalog_unavailable()
                return
            g.version=db.version(c)
            g.ready=g.version!='uninitialized' and db.schema_version(c)==db.SCHEMA_VERSION
        if not g.ready and request.endpoint not in ('setup','settings'):return catalog_unavailable()
    @app.context_processor
    def context():
        return dict(sources=db.SOURCES,pages=PAGES,nav_pages=enabled_pages,features=flags,home_endpoint=home_endpoint,
                    page_features=features.PAGE_FEATURES,sort_fields=valid.SORT_FIELDS,sort_labels=valid.SORT_LABELS,
                    catalog_version=g.get('version','uninitialized'))

    @app.template_filter('currency')
    def currency(value):
        return 'Unknown' if value is None or value==0 else ('-' if value<0 else '')+f'${abs(value):,.0f}'

    @app.errorhandler(valid.ValidationError)
    def invalid(error):
        if request.path.startswith('/api/'):return jsonify(errors=error.errors),400
        return render_template('error.html',message=str(error)),400

    @app.errorhandler(sqlite3.IntegrityError)
    def integrity(error):
        app.logger.warning('Rejected database write: %s',error)
        return render_template('error.html',message='That change conflicts with existing data. Check the selected IDs and try again.'),400

    @app.route('/setup')
    def setup():return render_template('setup.html')

    def listing(page_type):
        if not g.ready:return catalog_unavailable()
        errors={};f=dict(request.args)
        with connected() as c:
            try:
                f=valid.query(request.args,page_type,c)
                result=db.difference_rows(c,f) if page_type=='differences' else db.query_movies(c,page_type,f)
            except valid.ValidationError as e:
                errors=e.errors;result=dict(rows=[],total=0,size=50 if page_type=='index' else 25,sql='',excluded={})
            genre_list=db.genres(c)
            counts=db.stats(c,f.get('source','both')) if not errors and flags['dashboard'] and page_type in dashboard.DEFAULTS else None
            source_label='Combined sources' if f.get('source','both')=='both' else db.SOURCES[f['source']]
            dashboard_data=dashboard.cards(counts,result,source_label,page_type,flags) if counts is not None else None
            if page_type=='differences' and flags['dashboard'] and not errors:
                dashboard_data=dashboard.difference_cards(result)
        page=int(f.get('page') or 1) if not errors else 1
        def page_url(n):return url_for(page_type)+'?'+urlencode({**dict(request.args),'page':n})
        return render_template('listing.html',page_type=page_type,filters=f,errors=errors,result=result,genres=genre_list,
                               stats=counts,dashboard_data=dashboard_data,page=page,page_url=page_url),400 if errors else 200

    @app.route('/')
    def home():
        if request.args and flags['movie_search']:return redirect(url_for('index', **request.args))
        with connected() as c:
            counts = dict(movies=c.execute('SELECT COUNT(*) FROM films').fetchone()[0],
                          actors=c.execute('SELECT COUNT(*) FROM people').fetchone()[0])
        return render_template('home.html', counts=counts)

    @app.route('/movie-search')
    def index():return listing('index')

    @app.route('/knowledge-graph')
    def knowledge_graph():
        with connected() as c:genre_list=db.genres(c)
        return render_template('knowledge_graph.html', genres=genre_list)

    @app.route('/api/knowledge-graph/search')
    def knowledge_graph_search():
        with connected() as c:
            return jsonify(catalog_graph.search(c,catalog_graph.filters(request.args,c)))

    @app.route('/api/knowledge-graph/suggestions')
    def knowledge_graph_suggestions():
        with connected() as c:
            return jsonify(catalog_graph.suggestions(c,catalog_graph.filters(request.args,c),request.args.get('field','q')))

    @app.route('/api/knowledge-graph/view')
    def knowledge_graph_view():
        with connected() as c:
            if request.args.get('catalog_version') not in (None,db.version(c)):
                return jsonify(errors={'catalog':'The catalog changed. Clear the canvas and search again.'}),409
            return jsonify(catalog_graph.view(c,catalog_graph.filters(request.args,c),request.args.getlist('node'),request.args.get('expand')))


    def similarity_weights(raw):
        errors = {}
        weights = {}
        for group in similarity.GROUPS:
            weights[group] = valid.numeric(
                raw,
                f'w_{group}',
                errors,
                integer=False,
                minimum=0,
                maximum=similarity.MAX_WEIGHT,
                default=similarity.DEFAULT_WEIGHTS[group],
            )
        if errors:
            raise valid.ValidationError(errors)
        return weights

    def attach_similarity_reasons(c, results):
        person_ids = set()
        genre_ids = set()
        for result in results:
            for token in result['shared']:
                if token.startswith(('actor:', 'director:')):
                    try:
                        person_ids.add(int(token.split(':', 1)[1]))
                    except ValueError:
                        pass
                elif token.startswith('genre:'):
                    try:
                        genre_ids.add(int(token.split(':', 1)[1]))
                    except ValueError:
                        pass
        people = {}
        if person_ids:
            placeholders = ','.join('?' for _ in person_ids)
            people = dict(c.execute(f'SELECT id,name FROM people WHERE id IN ({placeholders})', sorted(person_ids)))
        genres = {}
        if genre_ids:
            placeholders = ','.join('?' for _ in genre_ids)
            genres = dict(c.execute(f'SELECT id,name FROM catalog_genres WHERE id IN ({placeholders})', sorted(genre_ids)))
        for result in results:
            reasons = []
            for token in result['shared']:
                if token.startswith('director:'):
                    reasons.append('Dir. ' + people.get(int(token[9:]), 'Director'))
                elif token.startswith('actor:'):
                    reasons.append(people.get(int(token[6:]), 'Actor'))
                elif token.startswith('genre:'):
                    reasons.append(genres.get(int(token[6:]), 'Genre'))
                else:
                    reasons.append(token[6:])
            result['reasons'] = reasons

    @app.route('/api/similar-movies/suggestions')
    def similar_movie_suggestions():
        query = request.args.get('q', '').strip()[:200]
        if len(query) < 2:
            return jsonify(movies=[], catalog_version=g.version)
        with connected() as c:
            rows = db.dictionaries(c.execute(
                '''SELECT f.id, f.title, COALESCE(MAX(fv.vote_count), 0) AS votes
                   FROM films f
                   LEFT JOIN film_values fv ON fv.movie_id = f.id
                   WHERE instr(lower(f.title), lower(?)) > 0
                   GROUP BY f.id
                   ORDER BY (instr(lower(f.title), lower(?)) = 1) DESC, votes DESC, f.title COLLATE NOCASE, f.id
                   LIMIT 15''',
                (query, query),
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
        return jsonify(movies=rows, catalog_version=g.version)

    @app.route('/api/similar-movies/recommend')
    def similar_movies_recommend():
        weights = similarity_weights(request.args)
        raw_id = request.args.get('movie_id')
        try:
            mid = int(raw_id)
            if abs(mid) > 9223372036854775807:
                raise ValueError()
        except (TypeError, ValueError):
            raise valid.ValidationError({'movie_id': 'Choose a valid movie from the catalog.'})
        with connected() as c:
            if not c.execute('SELECT 1 FROM films WHERE id=?', (mid,)).fetchone():
                raise valid.ValidationError({'movie_id': 'Choose a valid movie from the catalog.'})
            version = db.version(c)
            docs = similarity.load(app.config['DATABASE'], version)
            if docs is None:
                return jsonify(errors={'index': 'The similarity index is not ready.'}, index_ready=False, catalog_version=version), 503
            selected, results = similarity.recommend(docs, mid, weights=weights)
            attach_similarity_reasons(c, results)
        return jsonify(
            selected={'id': selected['id'], 'title': selected['title'], 'groups': selected.get('groups', [])},
            results=results,
            weights=weights,
            index_ready=True,
            catalog_version=version,
        )

    @app.route('/similar-movies')
    def similar_movies():
        query = request.args.get('q', '').strip()[:200]
        selected = None; results = []; choices = []; error = None
        try:
            weights = similarity_weights(request.args)
        except valid.ValidationError as exc:
            weights = dict(similarity.DEFAULT_WEIGHTS)
            error = str(exc)
        with connected() as c:
            docs = similarity.load(app.config['DATABASE'], db.version(c))
            if query:
                # instr treats percent/underscore as literal title characters.
                choices = db.dictionaries(c.execute("SELECT id,title FROM films WHERE instr(lower(title),lower(?))>0 ORDER BY title,id LIMIT 30", (query,)))
            raw_id = request.args.get('movie_id')
            if raw_id is not None and not error:
                try:
                    mid = int(raw_id)
                    if abs(mid)>9223372036854775807:raise ValueError()
                    if not c.execute('SELECT 1 FROM films WHERE id=?', (mid,)).fetchone():raise ValueError()
                    if docs is not None:
                        selected, results = similarity.recommend(docs, mid, weights=weights)
                        attach_similarity_reasons(c, results)
                except ValueError:error = 'Choose a valid movie from the catalog.'
        return render_template(
            'similar_movies.html',
            query=query,
            choices=choices,
            selected=selected,
            results=results,
            weights=weights,
            default_weights=similarity.DEFAULT_WEIGHTS,
            equal_weights=similarity.EQUAL_WEIGHTS,
            max_weight=similarity.MAX_WEIGHT,
            index_ready=docs is not None,
            error=error,
        ), 400 if error else 200

    @app.route('/settings', methods=['GET', 'POST'])
    def settings():
        session.setdefault('csrf', secrets.token_hex(32))
        error = None
        if request.method == 'POST':
            if not hmac.compare_digest(session['csrf'].encode(), request.form.get('csrf_token', '').encode()):
                abort(400, description='The form expired. Refresh the page and try again.')
            action = request.form.get('action')
            if action == 'rebuild-database':
                dataset = request.form.get('dataset', 'both')
                if dataset not in ('both', 'tmdb', 'movies', 'demo'):
                    error = 'Choose a valid dataset selection.'
                elif request.form.get('confirm') != 'yes':
                    error = 'Confirm that you want to back up and replace the movie database.'
                else:
                    try:
                        report = run_ingestion(app.config['DATA_DIR'], dataset, db_path=app.config['DATABASE'])
                        message = (f"Database rebuilt ({report['movies']:,} movies, {report['actors']:,} actors). "
                                   f"Backup saved to {Path(report['backup']).name}.")
                        if request.form.get('rebuild_similarity') == 'yes':
                            indexed = similarity.build(app.config['DATABASE'])
                            message += f' Similarity index rebuilt for {indexed:,} movies.'
                        flash(message, 'success')
                        return redirect(url_for('settings'), code=303)
                    except (ValueError, OSError, sqlite3.Error) as exc:
                        error = str(exc)
            elif action == 'rebuild-similarity':
                if not g.ready:
                    error = 'Initialize or rebuild the database before building the similarity index.'
                else:
                    try:
                        indexed = similarity.build(app.config['DATABASE'])
                        flash(f'Similarity index rebuilt for {indexed:,} movies.', 'success')
                        return redirect(url_for('settings'), code=303)
                    except (ValueError, OSError, sqlite3.Error) as exc:
                        error = str(exc)
            elif action == 'tmdb-enrich':
                creds = tmdb_api.get_credentials(app.config['TMDB_ENV_FILE'])
                if not g.ready:
                    error = 'Initialize the database before syncing from TMDB.'
                elif not (creds['read_token'] or creds['api_key']):
                    error = 'Add your TMDB API Read Access Token or API Key to .env first.'
                else:
                    try:
                        limit = int(request.form.get('limit', '25'))
                        if not 1 <= limit <= 200:
                            raise ValueError()
                    except ValueError:
                        error = 'Choose a batch size between 1 and 200.'
                    else:
                        include_values = request.form.get('include_values') == 'yes'
                        summary = tmdb_api.batch_enrich(app.config['DATABASE'], tmdb_cache_dir(), creds,
                                                        limit=limit, include_values=include_values)
                        msg = f"TMDB sync enriched {summary['enriched']} movies"
                        if summary['failed']:
                            msg += f" ({summary['failed']} failed)"
                        msg += f". Saved to {tmdb_api.CACHE_FILENAME}."
                        if summary['enriched'] and include_values:
                            msg += ' Catalog values updated — rebuild the similarity index if needed.'
                        flash(msg, 'success' if summary['enriched'] or not summary['failed'] else 'error')
                        return redirect(url_for('settings'), code=303)
            elif action == 'tmdb-import':
                creds = tmdb_api.get_credentials(app.config['TMDB_ENV_FILE'])
                feed = request.form.get('feed', 'popular')
                if not g.ready:
                    error = 'Initialize the database before importing from TMDB.'
                elif not (creds['read_token'] or creds['api_key']):
                    error = 'Add your TMDB API Read Access Token or API Key to .env first.'
                elif feed not in tmdb_api.FEEDS:
                    error = 'Choose a valid TMDB feed.'
                else:
                    try:
                        pages = int(request.form.get('pages', '1'))
                        if not 1 <= pages <= 5:
                            raise ValueError()
                    except ValueError:
                        error = 'Choose 1 to 5 pages to import.'
                    else:
                        try:
                            summary = tmdb_api.import_feed(app.config['DATABASE'], tmdb_cache_dir(), creds,
                                                           feed=feed, pages=pages)
                            msg = (f"Imported {summary['imported']} movies from TMDB {feed} "
                                   f"({summary['new_movies']} new, {summary['updated_movies']} updated). "
                                   f"Saved to {tmdb_api.CACHE_FILENAME}.")
                            if summary['failed']:
                                msg += f" ({summary['failed']} failed)"
                            flash(msg, 'success')
                            return redirect(url_for('settings'), code=303)
                        except tmdb_api.TmdbApiError as exc:
                            error = str(exc)
            elif action == 'tmdb-discover':
                creds = tmdb_api.get_credentials(app.config['TMDB_ENV_FILE'])
                if not g.ready:
                    error = 'Initialize the database before syncing from TMDB.'
                elif not (creds['read_token'] or creds['api_key']):
                    error = 'Add your TMDB API Read Access Token or API Key to .env first.'
                else:
                    current_year = datetime.now(timezone.utc).year
                    max_allowed_year = max(2030, current_year + 5)
                    try:
                        from_year = int(request.form.get('from_year', str(current_year)))
                        to_year = int(request.form.get('to_year', str(current_year)))
                        min_votes = int(request.form.get('min_votes', '50'))
                        raw_max = request.form.get('max_per_year', '').strip()
                        max_per_year = int(raw_max) if raw_max else None
                        if not (1870 <= from_year <= to_year <= max_allowed_year) or not (0 <= min_votes <= 100000):
                            raise ValueError()
                        if max_per_year is not None and not (1 <= max_per_year <= 10000):
                            raise ValueError()
                    except ValueError:
                        error = f'Enter a valid year range (1870–{max_allowed_year}), minimum votes (≥0), and optional per-year cap.'
                    else:
                        started = tmdb_api.JOB_MANAGER.start(
                            str(app.config['DATABASE']),
                            app.config['DATABASE'],
                            tmdb_cache_dir(),
                            creds,
                            from_year=from_year,
                            to_year=to_year,
                            min_votes=min_votes,
                            max_per_year=max_per_year,
                            skip_cached=request.form.get('skip_cached') == 'yes',
                            rebuild_similarity_fn=similarity.build if request.form.get('rebuild_similarity') == 'yes' else None,
                        )
                        flash('Started background TMDB year-by-year sync.' if started else 'A TMDB sync job is already running.',
                              'success' if started else 'error')
                        return redirect(url_for('settings'), code=303)
            elif action == 'tmdb-discover-cancel':
                stopped = tmdb_api.JOB_MANAGER.cancel(str(app.config['DATABASE']))
                flash('Stopping TMDB sync after current batch…' if stopped else 'No TMDB sync job is currently running.', 'success')
                return redirect(url_for('settings'), code=303)
            else:
                error = 'Choose a valid settings action.'

        db_status = dict(
            ready=g.ready,
            exists=Path(app.config['DATABASE']).exists(),
            version=g.version,
            counts=None,
            coverage=None,
            report=None,
        )
        media_counts = {'with_media': 0, 'with_poster': 0, 'with_imdb': 0, 'with_trailer': 0, 'api_enriched': 0}
        if g.ready:
            with connected() as c:
                db_status['counts'] = {
                    'movies': c.execute('SELECT COUNT(*) FROM films').fetchone()[0],
                    'actors': c.execute('SELECT COUNT(*) FROM people').fetchone()[0],
                    'directors': c.execute('SELECT COUNT(DISTINCT director_id) FROM film_directors').fetchone()[0],
                    'roles': c.execute('SELECT COUNT(*) FROM cast_roles').fetchone()[0],
                    'genres': c.execute('SELECT COUNT(*) FROM catalog_genres').fetchone()[0],
                }
                coverage_row = c.execute('''SELECT
                    MIN(CASE WHEN release_date GLOB '[0-9][0-9][0-9][0-9]*' THEN CAST(substr(release_date, 1, 4) AS INTEGER) END) min_year,
                    MAX(CASE WHEN release_date GLOB '[0-9][0-9][0-9][0-9]*' THEN CAST(substr(release_date, 1, 4) AS INTEGER) END) max_year,
                    MAX(CASE WHEN release_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' THEN release_date END) latest_date
                    FROM film_media
                    WHERE release_date IS NOT NULL AND release_date != '' ''').fetchone()
                db_status['coverage'] = {
                    'min_year': coverage_row['min_year'],
                    'max_year': coverage_row['max_year'],
                    'latest_date': coverage_row['latest_date'],
                }
                media_row = c.execute('''SELECT COUNT(*) total,
                    SUM(poster_path IS NOT NULL) posters,
                    SUM(imdb_id IS NOT NULL) imdb,
                    SUM(trailer_key IS NOT NULL) trailers,
                    SUM(media_source='tmdb_api') api_enriched
                    FROM film_media''').fetchone()
                media_counts = {
                    'with_media': media_row['total'] or 0,
                    'with_poster': media_row['posters'] or 0,
                    'with_imdb': media_row['imdb'] or 0,
                    'with_trailer': media_row['trailers'] or 0,
                    'api_enriched': media_row['api_enriched'] or 0,
                }
                row = c.execute("SELECT value FROM catalog_meta WHERE key='report'").fetchone()
                if row:
                    try:
                        db_status['report'] = json.loads(row[0])
                    except ValueError:
                        db_status['report'] = None
        sim_status = similarity.inspect(app.config['DATABASE'], g.version)
        if sim_status['updated_at']:
            sim_status['updated_display'] = datetime.fromtimestamp(sim_status['updated_at'], tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        else:
            sim_status['updated_display'] = None
        sim_status['size_mb'] = round(sim_status['size_bytes'] / (1024 * 1024), 2) if sim_status['size_bytes'] else 0
        current_year = datetime.now(timezone.utc).year
        max_catalog_year = (db_status['coverage'] or {}).get('max_year')
        if max_catalog_year and max_catalog_year <= 2017:
            default_from_year = min(max_catalog_year + 1, current_year)
        elif max_catalog_year:
            default_from_year = min(max_catalog_year, current_year)
        else:
            default_from_year = current_year
        tmdb_status = dict(
            configured=tmdb_api.has_credentials(app.config['TMDB_ENV_FILE']),
            cache=tmdb_api.cache_summary(tmdb_cache_dir()),
            coverage=media_counts,
            feeds=tmdb_api.FEEDS,
            discover_job=tmdb_api.JOB_MANAGER.status(str(app.config['DATABASE'])),
            default_from_year=default_from_year,
            default_to_year=current_year,
            max_year_limit=max(2030, current_year + 5),
        )
        return render_template('settings.html', db_status=db_status, sim_status=sim_status,
                               tmdb_status=tmdb_status, csrf_token=session['csrf'], error=error), 400 if error else 200

    @app.route('/api/settings/tmdb-sync-status')
    def tmdb_sync_status():
        return jsonify(tmdb_api.JOB_MANAGER.status(str(app.config['DATABASE'])))

    @app.route('/hidden-gems')
    def gems():return listing('gems')
    @app.route('/bombs')
    def bombs():return listing('bombs')
    @app.route('/source-differences')
    def differences():return listing('differences')

    @app.route('/sql-search', methods=['GET', 'POST'])
    def sql_search():
        sql = request.form.get('sql', sql_tools.DEFAULT_SQL)
        result = None
        error = None
        if request.method == 'POST':
            try:result = sql_tools.search(app.config['DATABASE'], sql)
            except ValueError as exc:error = str(exc)
        with connected() as c:
            schema = db.dictionaries(c.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"))
        return render_template('sql_search.html', sql=sql, result=result, error=error, schema=schema, examples=sql_tools.EXAMPLES), 400 if error else 200

    @app.route('/api/manual-entry/suggestions')
    def manual_movie_suggestions():
        with connected() as c:
            return jsonify(movies=db.manual_movie_suggestions(c, request.args.get('q', '')), catalog_version=g.version)

    @app.route('/api/manual-entry/movie')
    def manual_movie_lookup():
        errors = {}
        movie_id = valid.numeric(request.args, 'movie_id', errors, True, -9223372036854775807)
        if errors or movie_id is None:
            raise valid.ValidationError(errors or {'movie_id': 'Enter a valid movie ID.'})
        with connected() as c:
            payload = db.manual_movie_payload(c, movie_id)
            if not payload:
                return jsonify(errors={'movie_id': f'Movie #{movie_id} was not found in the catalog.'}), 404
            version = db.version(c)
        return jsonify(movie=payload, catalog_version=version)

    @app.route('/manual-entry', methods=['GET', 'POST'])
    def manual_entry():
        errors = {}
        session.setdefault('csrf', secrets.token_hex(32))
        entry_mode = 'create'
        delete_open = False
        loaded_movie = None
        values = MultiDict()
        cast_rows = [('', '', '', '')]
        director_rows = [('', '', '')]

        def populate_from_payload(payload):
            nonlocal entry_mode, loaded_movie, values, cast_rows, director_rows
            entry_mode = 'edit'
            loaded_movie = payload
            items = [
                ('entry_mode', 'edit'),
                ('movie_id', str(payload['id'])),
                ('title', payload['title'] or ''),
            ]
            for key in ('budget', 'revenue', 'vote_average', 'vote_count'):
                if payload.get(key) is not None:
                    items.append((key, str(payload[key])))
            media = payload.get('media') or {}
            for key in db.MEDIA_FIELDS:
                if media.get(key) is not None:
                    items.append((key, str(media[key])))
            for gid in payload.get('genre_ids') or []:
                items.append(('genre_ids', str(gid)))
            values = MultiDict(items)
            cast_rows = [
                (str(row['actor_id']), '', row['role'] or '', row['actor_name'] or '')
                for row in (payload.get('cast') or [])
            ] or [('', '', '', '')]
            director_rows = [
                (str(row['director_id']), '', row['director_name'] or '')
                for row in (payload.get('directors') or [])
            ] or [('', '', '')]

        if request.method == 'POST':
            if not hmac.compare_digest(session['csrf'].encode(), request.form.get('csrf_token', '').encode()):
                abort(400, description='The form expired. Refresh the page and try again.')
            action = request.form.get('action', 'save')
            if action == 'delete':
                delete_open = True
                try:
                    with connected() as c:
                        c.execute('BEGIN IMMEDIATE')
                        mid = valid.manual_delete(request.form, c)
                        removed = db.delete_movie(c, mid)
                    flash(f'Removed "{removed["title"]}" (Movie #{removed["id"]}) from the database.', 'success')
                    return redirect(url_for('manual_entry'), code=303)
                except valid.ValidationError as exc:
                    errors = exc.errors
                    with connected() as c:
                        mid = valid.numeric(request.form, 'movie_id', {}, True, -9223372036854775807)
                        if mid is not None:
                            payload = db.manual_movie_payload(c, mid)
                            if payload:
                                populate_from_payload(payload)
                            else:
                                values = MultiDict([('movie_id', request.form.get('movie_id', ''))])
            else:
                try:
                    with connected() as c:
                        c.execute('BEGIN IMMEDIATE')
                        entry = valid.manual_entry(request.form, c)
                        if entry['entry_mode'] == 'edit':
                            mid = db.save_manual_edit(c, entry)
                        else:
                            mid = db.add_manual_entry(c, entry)
                    if flags['movie_details']:
                        return redirect(url_for('movie_detail', movie_id=mid), code=303)
                    flash(f'Movie #{mid} saved successfully.', 'success')
                    return redirect(url_for('manual_entry'), code=303)
                except valid.ValidationError as exc:
                    errors = exc.errors
                    values = request.form
                    entry_mode = 'edit' if request.form.get('entry_mode') == 'edit' else 'create'
                    with connected() as c:
                        names = db.person_names(c, request.form.getlist('actor_id') + request.form.getlist('director_id'))
                        if entry_mode == 'edit':
                            mid = valid.numeric(request.form, 'movie_id', {}, True, -9223372036854775807)
                            if mid is not None:
                                loaded_movie = db.manual_movie_payload(c, mid)
                    cast_rows = [
                        (aid, aname, role, names.get(int(aid), '') if aid.strip().lstrip('-').isdigit() else '')
                        for aid, aname, role in zip(request.form.getlist('actor_id'), request.form.getlist('actor_name'), request.form.getlist('role'))
                    ] or [('', '', '', '')]
                    director_rows = [
                        (did, dname, names.get(int(did), '') if did.strip().lstrip('-').isdigit() else '')
                        for did, dname in zip(request.form.getlist('director_id'), request.form.getlist('director_name'))
                    ] or [('', '', '')]
        elif 'movie_id' in request.args and request.args.get('movie_id', '').strip():
            with connected() as c:
                mid = valid.numeric(request.args, 'movie_id', errors, True, -9223372036854775807)
                if mid is not None:
                    payload = db.manual_movie_payload(c, mid)
                    if payload:
                        populate_from_payload(payload)
                    else:
                        errors['movie_id'] = f'Movie #{mid} was not found in the catalog.'
                        values = MultiDict([('movie_id', request.args.get('movie_id', '').strip())])

        with connected() as c:
            genre_list = db.genres(c)
        return render_template(
            'manual_entry.html',
            values=values,
            errors=errors,
            genres=genre_list,
            cast_rows=cast_rows,
            director_rows=director_rows,
            entry_mode=entry_mode,
            loaded_movie=loaded_movie,
            delete_open=delete_open,
            confirm_delete_value=request.form.get('confirm_delete', '') if request.method == 'POST' else '',
            csrf_token=session['csrf'],
        ), 400 if errors else 200

    @app.route('/movie/<int(signed=True):movie_id>')
    def movie_detail(movie_id):
        with connected() as c:
            movie=db.movie_detail(c,movie_id)
            if not movie:abort(404)
        if movie_id > 0 and movie.get('media', {}).get('media_source') != 'tmdb_api':
            creds = tmdb_api.get_credentials(app.config['TMDB_ENV_FILE'])
            if creds['read_token'] or creds['api_key']:
                try:
                    with db.connection(app.config['DATABASE']) as wc:
                        tmdb_api.enrich_movie(wc, tmdb_cache_dir(), movie_id, creds,
                                              include_values=False, include_credits=False)
                    with connected() as c:
                        movie = db.movie_detail(c, movie_id) or movie
                except (tmdb_api.TmdbApiError, sqlite3.Error) as exc:
                    app.logger.warning('TMDB enrichment skipped for movie %s: %s', movie_id, exc)
        return render_template('detail.html',movie=movie)

    @app.route('/six-degrees')
    def degrees():
        errors={};f=dict(request.args);result=None
        with connected() as c:
            try:
                f=valid.query(request.args,'degrees',c)
                if not flags['interactive_graph']:f['depth']=0
                if f['start'] is not None and f['end'] is not None:result=graph.result(c,app.config['DATABASE'],f)
            except valid.ValidationError as e:errors=e.errors
        with connected() as c:
            labels={key:(c.execute('SELECT name FROM people WHERE id=?',(f.get(key),)).fetchone() or [''])[0] for key in ('start','end')}
        return render_template('degrees.html',page_type='degrees',filters=f,errors=errors,graph_result=result,actor_labels=labels,dashboard_data=dashboard.degree_cards() if flags['dashboard'] else None),400 if errors else 200

    @app.route('/api/actor-statistics')
    def actor_statistics_api():
        with connected() as c:
            f=valid.query(request.args,'degrees',c)
            if f['start'] is None:raise valid.ValidationError({'start':'Select a starting person.'})
            out=graph.actor_statistics(c,app.config['DATABASE'],f['start'],f['source'],f['network'])
            out['dashboard']=dashboard.degree_cards(out)
            return jsonify(out)

    @app.route('/api/actors')
    def actors_api():
        kind=request.args.get('kind')
        if kind not in (None,'','actor','director'):kind=None
        with connected() as c:return jsonify(actors=db.suggestions(c,request.args.get('q','')[:100],kind=kind or None),catalog_version=db.version(c))

    @app.route('/api/connections')
    @app.route('/api/neighborhood')
    def connections_api():
        with connected() as c:
            f=valid.query(request.args,'degrees',c)
            if not flags['interactive_graph']:f['depth']=0
            if f['start'] is None or f['end'] is None:raise valid.ValidationError({'actors':'Select two actors.'})
            return jsonify(graph.result(c,app.config['DATABASE'],f))

    @app.route('/api/expand-node')
    def expand_node_api():
        with connected() as c:
            f=valid.query(request.args,'degrees',c)
            errors={}
            node=request.args.get('node','').split(':')
            if len(node)!=2 or node[0] not in ('actor','movie'):
                raise valid.ValidationError({'node':'Choose an actor or movie node.'})
            entity_id=valid.numeric({'id':node[1]},'id',errors,True,-9223372036854775807)
            offset=valid.numeric(request.args,'offset',errors,True,0,1_000_000,0)
            limit=valid.numeric(request.args,'limit',errors,True,1,15,15)
            if errors:raise valid.ValidationError(errors)
            table='people' if node[0]=='actor' else 'films'
            if entity_id is None or not c.execute(f'SELECT 1 FROM {table} WHERE id=?',(entity_id,)).fetchone():
                return jsonify(errors={'node':'This node is absent from the current catalog.'}),404
            if request.args.get('catalog_version') not in (None,db.version(c)):
                return jsonify(errors={'catalog':'The catalog changed. Find the connection again before expanding.'}),409
            return jsonify(graph.expand(c,app.config['DATABASE'],node[0],entity_id,f['source'],offset,limit,f['network']))

    @app.cli.command('build-similarity-index')
    @click.option('--benchmark', is_flag=True, help='Estimate time from a sample without building the index.')
    def build_similarity_index(benchmark):
        if benchmark:click.echo(json.dumps(similarity.benchmark(app.config['DATABASE'])))
        else:click.echo(f"Indexed {similarity.build(app.config['DATABASE']):,} movies.")

    @app.cli.command('init-db')
    def init_command():
        try:db.init_db(app.config['DATABASE'])
        except ValueError as error:raise click.ClickException(str(error)) from error
        click.echo('Schema initialized. Import a catalog with rebuild-catalog or src/ingest_data.py.')

    @app.cli.command('rebuild-catalog')
    @click.option('--dataset',type=click.Choice(['both','tmdb','movies','demo']),default='both')
    @click.confirmation_option(prompt='Back up and rebuild the movie catalog?')
    def rebuild_catalog(dataset):
        click.echo(json.dumps(run_ingestion(app.config['DATA_DIR'],dataset,db_path=app.config['DATABASE']),indent=2))

    @app.cli.command('sync-tmdb')
    @click.option('--enrich', type=int, default=0, help='Enrich up to N uncached movies with TMDB metadata.')
    @click.option('--feed', type=click.Choice(tmdb_api.FEEDS), default=None, help='Import a TMDB movie feed.')
    @click.option('--pages', type=int, default=1, help='Pages (1-5) to import from the chosen feed.')
    @click.option('--from-year', type=int, default=None, help='Discover releases starting from this year (e.g. 2018).')
    @click.option('--to-year', type=int, default=None, help='Discover releases up to this year (e.g. 2026).')
    @click.option('--min-votes', type=int, default=50, help='Minimum TMDB vote count filter for discovery.')
    @click.option('--max-per-year', type=int, default=None, help='Optional cap on discovered movies per year.')
    @click.option('--no-skip-cached', is_flag=True, help='Re-fetch movies already in tmdb_api_cache.csv.')
    @click.option('--rebuild-similarity', is_flag=True, help='Rebuild similarity index after sync.')
    @click.option('--no-values', is_flag=True, help='Only cache display metadata without adding tmdb_api film_values.')
    @click.option('--backfill-directors', type=int, default=0, help='Fetch directors for up to N TMDB-API-cached movies missing directors.')
    def sync_tmdb(enrich, feed, pages, from_year, to_year, min_votes, max_per_year, no_skip_cached, rebuild_similarity, no_values, backfill_directors):
        creds = tmdb_api.get_credentials(app.config['TMDB_ENV_FILE'])
        if not (creds['read_token'] or creds['api_key']):
            raise click.ClickException('Set TMDB_READ_TOKEN or TMDB_API_KEY in .env first.')
        out = {}
        if enrich > 0:
            out['enrich'] = tmdb_api.batch_enrich(app.config['DATABASE'], tmdb_cache_dir(), creds,
                                                  limit=enrich, include_values=not no_values)
        if backfill_directors > 0:
            out['backfill_directors'] = tmdb_api.backfill_directors(
                app.config['DATABASE'], tmdb_cache_dir(), creds, limit=backfill_directors
            )
            if rebuild_similarity and out['backfill_directors']['updated']:
                out['indexed_movies'] = similarity.build(app.config['DATABASE'])
        if feed:
            out['import'] = tmdb_api.import_feed(app.config['DATABASE'], tmdb_cache_dir(), creds,
                                                 feed=feed, pages=pages)
        if from_year is not None or to_year is not None:
            fy = from_year if from_year is not None else to_year
            ty = to_year if to_year is not None else from_year
            out['discover'] = tmdb_api.discover_sync(
                app.config['DATABASE'], tmdb_cache_dir(), creds,
                from_year=fy, to_year=ty, min_votes=min_votes, max_per_year=max_per_year,
                skip_cached=not no_skip_cached,
                rebuild_similarity_fn=similarity.build if rebuild_similarity else None,
            )
        if not out:
            raise click.ClickException('Pass --enrich N, --backfill-directors N, --feed <feed>, or --from-year/--to-year.')
        click.echo(json.dumps(out, indent=2))

    return app

if __name__=='__main__':create_app().run(host='127.0.0.1',port=5000)
