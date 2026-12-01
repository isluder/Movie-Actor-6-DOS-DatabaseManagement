import csv
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src import database as db, graph, validation, features
from src.app import create_app
from src.sql_search import EXAMPLES
from src.ingest_data import run_ingestion, stage_catalog, activate


def fixtures(root):
    for source,folder,movie_name,credits_name in [('tmdb','TMDB 5000 Movie Dataset','tmdb_5000_movies.csv','tmdb_5000_credits.csv'),('movies','The Movies Dataset','movies_metadata.csv','credits.csv')]:
        path=Path(root)/folder;path.mkdir()
        values=[dict(id=1,title="Apostrophe's Movie",budget=10000000,revenue=5000000,vote_average=7.5 if source=='movies' else 8,vote_count=100,genres=json.dumps([dict(id=18,name='Drama')]),
                     overview='A test plot summary.' if source=='movies' else '',imdb_id='tt0114709' if source=='movies' else '',
                     poster_path='/poster1.jpg' if source=='movies' else '',release_date='1995-11-22',runtime=81,tagline='To infinity',homepage='https://example.com'),
                dict(id=2,title='Second',budget=1000000,revenue=2000000,vote_average=8,vote_count=200,genres='[]',
                     overview='',imdb_id='',poster_path='',release_date='',runtime='',tagline='',homepage=''),
                dict(id=3,title='No known budget',budget=0,revenue=0,vote_average=9,vote_count=100,genres='[]',
                     overview='',imdb_id='',poster_path='',release_date='',runtime='',tagline='',homepage='')]
        if source=='movies':
            values += [dict(values[1]),{**values[1],'vote_average':9},{**values[2],'id':'not-an-id'}]
        else:values += [{**values[2],'id':4,'title':'TMDB exclusive'}]
        with (path/movie_name).open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(values[0]));w.writeheader();w.writerows(values)
        key='movie_id' if source=='tmdb' else 'id'
        with (path/credits_name).open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=[key,'cast']);w.writeheader()
            for mid,actors in [(1,[(10,'Same Name','Hero'),(11,'Same Name','Villain'),(10,'Same Name','Narrator')]),(2,[(11,'Same Name','Other'),(12,'Third Actor','Lead')]),(3,[])]:
                w.writerow({key:mid,'cast':json.dumps([dict(id=i,name=n,character=r) for i,n,r in actors])})


class AppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory();cls.root=Path(cls.temp.name);fixtures(cls.root)
        cls.feature_config=cls.root/'test-features.yaml'
        cls.feature_config.write_text('application_features: {}\n')
        cls.seed=cls.root/'seed.db';run_ingestion(cls.root,'both',db_path=cls.seed)
    @classmethod
    def tearDownClass(cls):cls.temp.cleanup()

    def setUp(self):
        self.temp_case=tempfile.TemporaryDirectory();self.path=Path(self.temp_case.name)/'test.db'
        with db.connection(self.seed) as source,db.connection(self.path) as target:source.backup(target)
        self.app=create_app(dict(TESTING=True,DATABASE=str(self.path),DATA_DIR=str(self.root),SECRET_KEY='test-secret',FEATURE_CONFIG=str(self.feature_config),TMDB_ENV_FILE=str(self.root/'missing.env'),TMDB_CACHE_DIR=str(self.temp_case.name)))
        self.client=self.app.test_client()
    def tearDown(self):self.temp_case.cleanup()

    def test_home_and_new_feature_switches(self):
        home=self.client.get('/')
        self.assertIn(b'Every movie has a connection',home.data)
        for path in ['/movie-search','/similar-movies','/knowledge-graph','/hidden-gems','/bombs','/six-degrees']:
            self.assertIn(('href="'+path+'"').encode(),home.data)
        disabled=self.feature_app({'similar_movies':False,'knowledge_graph':False}).test_client()
        for path in ['/similar-movies','/knowledge-graph']:
            self.assertEqual(disabled.get(path).status_code,404)
            self.assertNotIn(('href="'+path+'"').encode(),disabled.get('/').data)

    def test_similarity_index_and_ranking(self):
        from src import similarity
        self.assertFalse(similarity.index_path(self.path).exists())
        self.assertIn(b'index is not ready',self.client.get('/similar-movies').data)
        benchmark=similarity.benchmark(self.path,2)
        self.assertEqual(benchmark['movies'],4)
        self.assertFalse(similarity.index_path(self.path).exists())
        with db.connection(self.path) as c:
            docs=similarity.documents(c)
            first=next(d for d in docs if d['id']==1)
            self.assertEqual(len([t for t in first['tokens'] if t.startswith('actor:')]),2)
        self.assertEqual(similarity.build(self.path),4)
        with db.connection(self.path) as c:docs=similarity.load(self.path,db.version(c))
        chosen,related=similarity.recommend(docs,1)
        self.assertEqual(related[0]['id'],2)
        self.assertTrue(all(0<r['score']<=1 and r['id']!=1 for r in related))
        self.assertEqual(len(related),1)
        page=self.client.get('/similar-movies?movie_id=1')
        self.assertEqual(page.status_code,200)
        self.assertIn(b'Second',page.data)
        self.assertIn(b'Same Name',page.data)
        self.assertNotIn(b'index is not ready',page.data)
        self.assertIn(b'Choose your starting movie',self.client.get('/similar-movies?q=Apostrophe').data)
        for raw in ['abc','999','9'*30]:
            self.assertEqual(self.client.get('/similar-movies?movie_id='+raw).status_code,400)
        with db.connection(self.path) as c:db.bump_version(c)
        self.assertIn(b'index is not ready',self.client.get('/similar-movies?movie_id=1').data)
        self.assertEqual(similarity.build(self.path),4)
        self.assertNotIn(b'index is not ready',self.client.get('/similar-movies').data)

    def test_similar_movie_autocomplete_and_settings(self):
        from src import similarity
        suggestions=self.client.get('/api/similar-movies/suggestions?q=Sec').json
        self.assertEqual(suggestions['movies'][0]['title'],'Second')
        self.assertEqual(self.client.get('/api/similar-movies/suggestions?q=S').json['movies'],[])
        similar_html=self.client.get('/similar-movies').data
        self.assertIn(b'type="text"',similar_html)
        self.assertIn(b'data-movie-autocomplete="similar-suggestions"',similar_html)
        self.assertIn(b'href="/settings"',similar_html)

        settings_page=self.client.get('/settings')
        self.assertEqual(settings_page.status_code,200)
        self.assertIn(b'Not built',settings_page.data)
        settings_text=settings_page.data.decode()
        self.assertLess(settings_text.index('<h2>Database</h2>'),settings_text.index('<h2>Similarity Index</h2>'))
        self.assertLess(settings_text.index('<h2>Similarity Index</h2>'),settings_text.index('<h2>TMDB API Sync</h2>'))
        self.assertLess(settings_text.index('<h2>TMDB API Sync</h2>'),settings_text.index('<h2>Year-by-Year Discovery</h2>'))
        self.assertNotIn('Catch Up 2018',settings_text)
        self.assertNotIn('tapers off after',settings_text)
        self.assertEqual(self.client.post('/settings',data={'action':'rebuild-similarity'}).status_code,400)
        with self.client.session_transaction() as session:token=session['csrf']
        rebuilt_sim=self.client.post('/settings',data={'csrf_token':token,'action':'rebuild-similarity'})
        self.assertEqual(rebuilt_sim.status_code,303)
        self.assertIn(b'Similarity index rebuilt for 4 movies',self.client.get('/settings').data)
        self.assertTrue(similarity.index_path(self.path).exists())
        with db.connection(self.path) as c:db.bump_version(c)
        self.assertIn(b'Out of date',self.client.get('/settings').data)

        self.assertEqual(self.client.post('/settings',data={'csrf_token':token,'action':'rebuild-database','dataset':'both'}).status_code,400)
        rebuilt_db=self.client.post('/settings',data={'csrf_token':token,'action':'rebuild-database','dataset':'both','confirm':'yes','rebuild_similarity':'yes'})
        self.assertEqual(rebuilt_db.status_code,303)
        after=self.client.get('/settings').data
        self.assertIn(b'Database rebuilt (4 movies, 3 actors)',after)
        self.assertIn(b'Similarity index rebuilt for 4 movies',after)
        self.assertNotIn(b'index is not ready',self.client.get('/similar-movies').data)

        # Settings can also initialize a brand-new database from scratch.
        fresh_path=Path(self.temp_case.name)/'fresh.db'
        fresh_client=create_app(dict(TESTING=True,DATABASE=str(fresh_path),DATA_DIR=str(self.root),SECRET_KEY='test-secret',FEATURE_CONFIG=str(self.feature_config))).test_client()
        self.assertEqual(fresh_client.get('/settings').status_code,200)
        with fresh_client.session_transaction() as session:fresh_token=session['csrf']
        self.assertEqual(fresh_client.post('/settings',data={'csrf_token':fresh_token,'action':'rebuild-database','dataset':'both','confirm':'yes'}).status_code,303)
        self.assertEqual(fresh_client.get('/movie-search').status_code,200)

    def test_movie_cast_and_missing_cast_message(self):
        populated=self.client.get('/movie/1')
        self.assertIn(b'Same Name',populated.data)
        self.assertIn(b'Hero',populated.data)
        self.assertIn(b'The Movies Dataset</td>',populated.data)
        self.assertIn(b'TMDB 5000</td>',populated.data)
        self.assertNotIn(b'No cast or role records',populated.data)
        empty=self.client.get('/movie/3')
        self.assertIn(b'No cast or role records are available',empty.data)
        self.assertNotIn(b'<th>Actor</th>',empty.data)

    def test_catalog_graph_search_expansion_and_read_only(self):
        base='/api/knowledge-graph/'
        with db.connection(self.path) as c:before='\n'.join(c.iterdump())
        found=self.client.get(base+'search?kind=movie&q=Same+Name').json
        self.assertEqual({r['id'] for r in found['results']},{'movie:1','movie:2'})
        actors=self.client.get(base+'search?kind=actor&q=Same+Name&min_revenue=1000000').json
        self.assertEqual({r['id'] for r in actors['results']},{'actor:10','actor:11'})
        genres=self.client.get(base+'search?kind=genre&q=Drama').json
        self.assertEqual(genres['results'][0]['id'],'genre:18')
        data=self.client.get(base+'view?node=movie:1&expand=movie:1').json
        self.assertEqual({n['data']['id'] for n in data['nodes']},{'movie:1','actor:10','actor:11','genre:18'})
        self.assertEqual({e['data']['kind'] for e in data['edges']},{'cast','genre'})
        credit=next(e['data'] for e in data['edges'] if e['data']['id']=='cast:1:10')
        self.assertEqual({r['role'] for r in credit['details']},{'Hero','Narrator'})
        self.assertEqual({r['source'] for r in credit['details']},{'movies','tmdb'})
        cast=self.client.get(base+'view?node=movie:1&expand=movie:1&edge=cast&role=Hero').json
        self.assertEqual({n['data']['id'] for n in cast['nodes']},{'movie:1','actor:10'})
        expanded=self.client.get(base+'view?node=actor:11&expand=actor:11&min_revenue=4000000').json
        self.assertEqual({n['data']['id'] for n in expanded['nodes']},{'actor:11','movie:1'})
        # Under source=movies, Movie 2 has conflicting variants so it cannot qualify for a financial filter.
        ambiguous=self.client.get(base+'search?kind=movie&source=movies&min_revenue=1').json
        self.assertNotIn('movie:2',{r['id'] for r in ambiguous['results']})
        # Under default Combined mode, Movie 2 uses its coherent TMDB record.
        combined_fin=self.client.get(base+'search?kind=movie&min_revenue=1').json
        self.assertIn('movie:2',{r['id'] for r in combined_fin['results']})
        genre=self.client.get(base+'view?node=genre:18&expand=genre:18&edge=genre').json
        self.assertEqual({n['data']['id'] for n in genre['nodes']},{'movie:1','genre:18'})
        changed=self.client.get(base+'view?node=movie:1&node=actor:10&min_budget=20000000').json
        self.assertNotIn('movie:1',{n['data']['id'] for n in changed['nodes']})
        with db.connection(self.path) as c:self.assertEqual(before,'\n'.join(c.iterdump()))
        self.assertEqual(self.client.post(base+'view').status_code,405)

    def test_catalog_graph_validation_and_limits(self):
        base='/api/knowledge-graph/'
        for args in ['kind=sql','source=bad','min_budget=-1','min_revenue=NaN','min_budget=9&max_budget=1','edge=unknown','genre_id=999','offset=-1']:
            self.assertEqual(self.client.get(base+'search?'+args).status_code,400,args)
        for args in ['node=films:1','node=movie:9999999999999999999999','expand=actor:999','node=movie:1;DROP']:
            self.assertEqual(self.client.get(base+'view?'+args).status_code,400,args)
        self.assertEqual(self.client.get(base+'view?catalog_version=old').status_code,409)
        self.assertEqual(self.client.get(base+'view',query_string=[('node','actor:10')]*301).status_code,400)
        disabled=self.feature_app({'knowledge_graph':False}).test_client()
        for path in ['search','view']:self.assertEqual(disabled.get(base+path).status_code,404)
        # Independent of Six Degrees and its visualization switch.
        enabled=self.feature_app({'six_degrees':False,'interactive_graph':False}).test_client()
        self.assertEqual(enabled.get(base+'view?expand=movie:1').status_code,200)
        with db.connection(self.path) as c:
            c.executemany('INSERT INTO people VALUES(?,?)',[(100+i,'Extra') for i in range(25)])
            c.executemany("INSERT INTO cast_roles VALUES(1,?,'Extra','movies',0)",[(100+i,) for i in range(25)])
        first=self.client.get(base+'view?node=movie:1&expand=movie:1&edge=cast').json
        self.assertEqual(len(first['nodes']),21)
        self.assertTrue(first['has_more'])
        query=[('node',n['data']['id']) for n in first['nodes']]+[('expand','movie:1'),('edge','cast')]
        second=self.client.get(base+'view',query_string=query).json
        self.assertEqual(len(second['nodes']),28)
        self.assertFalse(second['has_more'])

    def test_direct_script_startup_catalog_graph(self):
        import subprocess
        import sys
        script = """
import os, runpy, sys
from flask import Flask
from unittest.mock import patch
os.environ['MOVIE_CONFIG_FILE']=sys.argv[3]
sys.path.insert(0,str(__import__('pathlib').Path(sys.argv[1]).parent))
def check(app, *args, **kwargs):
    app.config.update(TESTING=True,DATABASE=sys.argv[2])
    client=app.test_client()
    for url in ['/api/knowledge-graph/search?kind=genre&q=Drama',
                '/api/knowledge-graph/suggestions?kind=actor&q=Same',
                '/api/knowledge-graph/view?node=movie:1&expand=movie:1']:
        response=client.get(url)
        assert response.status_code==200, (url,response.status_code)
        assert response.is_json
with patch.object(Flask,'run',check):
    runpy.run_path(sys.argv[1],run_name='__main__')
"""
        result=subprocess.run([sys.executable,'-c',script,str(Path('src/app.py').resolve()),str(self.path),str(self.feature_config)],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)

    def test_catalog_graph_suggestions(self):
        base='/api/knowledge-graph/suggestions'
        with db.connection(self.path) as c:before='\n'.join(c.iterdump())
        suggestions=self.client.get(base+'?kind=movie&q=Same').json['suggestions']
        self.assertIn({'kind':'actor','value':'Same Name'},suggestions)
        self.assertIn({'kind':'genre','value':'Drama'},self.client.get(base+'?kind=movie&q=Dra').json['suggestions'])
        self.assertIn({'kind':'movie','value':"Apostrophe's Movie"},self.client.get(base+'?kind=movie&q=Apo').json['suggestions'])
        self.assertIn({'kind':'role','value':'Hero'},self.client.get(base+'?field=role&role=He').json['suggestions'])
        self.assertEqual(self.client.get(base+'?kind=actor&q=Third&source=movies&min_revenue=1').json['suggestions'],[])
        self.assertIn({'kind':'actor','value':'Third Actor'},self.client.get(base+'?kind=actor&q=Third&min_revenue=1').json['suggestions'])
        self.assertEqual(self.client.get(base+'?q=A').json['suggestions'],[])
        self.assertEqual(self.client.get(base+'?field=unknown').status_code,400)
        self.assertEqual(self.feature_app({'knowledge_graph':False}).test_client().get(base+'?q=Same').status_code,404)
        with db.connection(self.path) as c:self.assertEqual(before,'\n'.join(c.iterdump()))

    def test_all_pages_and_related_apis_can_be_disabled_in_yaml(self):
        routes={
            'home':['/'], 'movie_details':['/movie/1'], 'setup':['/setup'],
            'movie_search':['/movie-search'], 'hidden_gems':['/hidden-gems'],
            'box_office':['/bombs'], 'source_differences':['/source-differences'],
            'six_degrees':['/six-degrees','/api/connections','/api/actor-statistics'],
            'interactive_graph':['/api/neighborhood','/api/expand-node'],
            'similar_movies':['/similar-movies','/api/similar-movies/suggestions','/api/similar-movies/recommend?movie_id=1'], 'sql_search':['/sql-search'],
            'manual_entry':['/manual-entry','/api/manual-entry/suggestions','/api/manual-entry/movie?movie_id=1'], 'settings':['/settings','/api/settings/tmdb-sync-status'], 'knowledge_graph':['/knowledge-graph',
                '/api/knowledge-graph/search','/api/knowledge-graph/view','/api/knowledge-graph/suggestions'],
        }
        config=Path(self.temp_case.name)/'all-page-switches.yaml'
        for key,paths in routes.items():
            config.write_text('application_features:\n  '+features.LABELS[key]+': Disable\n')
            client=self.feature_app(config_file=config).test_client()
            for path in paths:
                with self.subTest(feature=key,path=path):
                    response=client.get(path)
                    if path=='/':
                        self.assertEqual(response.location,'/movie-search')
                        self.assertEqual(client.get(response.location).status_code,200)
                    else:self.assertEqual(response.status_code,404)
                    if path.startswith('/api/'):self.assertTrue(response.is_json)
            if key in ('manual_entry','sql_search'):
                self.assertEqual(client.post(paths[0]).status_code,404)
            landing=client.get('/',follow_redirects=True)
            for path in paths:
                if path not in ('/',) and not path.startswith('/api/'):
                    self.assertNotIn(('href="'+path+'"').encode(),landing.data)
        # Every application endpoint must have a switch or an explicit shared policy.
        covered=set(features.ENDPOINT_FEATURES)|{'static','actors_api'}
        self.assertTrue({rule.endpoint for rule in self.app.url_map.iter_rules()}<=covered)
        config.write_text('application_features:\n'+''.join('  '+label+': Disable\n' for label in features.LABELS.values()))
        off=self.feature_app(config_file=config).test_client()
        for path in [path for paths in routes.values() for path in paths]+['/api/actors']:
            self.assertEqual(off.get(path).status_code,404,path)
        with off.get('/static/style.css') as response:self.assertEqual(response.status_code,200)
        # A utility page can be the only enabled destination, without redirect loops.
        for key,path in [('knowledge_graph','/knowledge-graph'),('sql_search','/sql-search'),('manual_entry','/manual-entry')]:
            flags={key:False for key in features.LABELS};flags[key]=True
            client=self.feature_app(flags).test_client()
            response=client.get('/')
            self.assertEqual(response.location,path)
            self.assertEqual(client.get(path).status_code,200)

    def test_disabled_details_and_setup_have_no_indirect_links(self):
        from src import similarity
        similarity.build(self.path)
        app=self.feature_app({'movie_details':False,'setup':False})
        client=app.test_client()
        for path in ['/movie-search','/hidden-gems','/bombs','/source-differences','/similar-movies?movie_id=1','/six-degrees?start=10&end=12']:
            response=client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertNotIn(b'href="/movie/',response.data)
            self.assertIn(b'data-movie-details="disabled"',response.data)
        client.get('/manual-entry')
        with client.session_transaction() as session:token=session['csrf']
        saved=client.post('/manual-entry',data={'csrf_token':token,'title':'No details redirect'})
        self.assertEqual(saved.location,'/manual-entry')
        self.assertIn(b'saved successfully',client.get(saved.location).data)
        app.config['DATABASE']=str(Path(self.temp_case.name)/'absent.db')
        response=client.get('/movie-search')
        self.assertEqual(response.status_code,503)
        self.assertNotIn(b'init-db',response.data)
        self.assertEqual(client.get('/setup').status_code,404)

    def test_degrees_to_builder_and_combined_sources(self):
        page=self.client.get('/six-degrees?start=10&end=12')
        self.assertIn(b'id="graph-explore-builder"',page.data)
        self.assertIn(b'target="_blank" rel="noopener"',page.data)
        disabled=self.feature_app({'knowledge_graph':False}).test_client()
        self.assertNotIn(b'id="graph-explore-builder"',disabled.get('/six-degrees?start=10&end=12').data)
        base='/api/knowledge-graph/'
        data=self.client.get(base+'view?source=both&node=movie:1&expand=movie:1').json
        self.assertEqual({n['data']['id'] for n in data['nodes']},{'movie:1','actor:10','actor:11','genre:18'})
        self.assertEqual(len({e['data']['id'] for e in data['edges']}),len(data['edges']))
        for edge in data['edges']:
            self.assertEqual({r['source'] for r in edge['data']['details']},{'movies','tmdb'})
        found=self.client.get(base+'search?source=both&kind=movie&q=TMDB+exclusive').json
        self.assertIn('movie:4',{r['id'] for r in found['results']})
        self.assertEqual(self.client.get(base+'search?source=both&min_budget=1').status_code,200)
        self.assertEqual(self.client.get(base+'suggestions?source=both&q=Same').status_code,200)
        self.assertEqual(self.client.get(base+'view?source=both&node=genre:18&expand=genre:18').status_code,200)

    def test_import_coverage_and_variants(self):
        with db.connection(self.path) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM films').fetchone()[0],4)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM film_values WHERE movie_id=2 AND source='movies'").fetchone()[0],2)
            self.assertEqual(json.loads(c.execute("SELECT value FROM catalog_meta WHERE key='report'").fetchone()[0])['sources']['movies']['movies_rejected'],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM cast_roles WHERE actor_id=10 AND movie_id=1 AND source='movies'").fetchone()[0],2)
            self.assertFalse(c.execute('PRAGMA foreign_key_check').fetchall())

    def test_pages_render_and_pagination(self):
        for url in ['/','/movie-search','/knowledge-graph','/similar-movies','/hidden-gems','/bombs','/source-differences','/source-differences?field=vote_average','/movie/1','/six-degrees','/six-degrees?start=10&end=12&depth=1']:
            with self.subTest(url=url):self.assertEqual(self.client.get(url).status_code,200)
        with db.connection(self.path) as c:
            c.executemany('INSERT INTO films(id,title) VALUES(?,?)',[(i,'Extra '+str(i)) for i in range(100,160)])
        response=self.client.get('/movie-search')
        self.assertIn(b'64 matches',response.data)
        self.assertIn(b'Next',response.data)

    def feature_app(self, flags=None, config_file=None):
        config=dict(TESTING=True,DATABASE=str(self.path),DATA_DIR=str(self.root),SECRET_KEY='test-secret',FEATURE_CONFIG=str(self.feature_config),FEATURES=flags or {})
        if config_file is not None:config['FEATURE_CONFIG']=config_file
        return create_app(config)

    def test_yaml_feature_configuration(self):
        config=Path(self.temp_case.name)/'features.yaml'
        config.write_text('application_features:\n  Movie Search: Disable\n')
        app=self.feature_app(config_file=config)
        client=app.test_client()
        self.assertEqual(client.get('/movie-search').status_code,404)
        self.assertEqual(client.get('/password').status_code,404)
        self.assertNotIn(b'>Movie Search</a>',client.get('/hidden-gems').data)
        self.assertIn(b'Bombed at the Box Office',client.get('/bombs').data)
        # A running process uses its startup snapshot until restarted.
        config.write_text('application_features:\n  Movie Search: Enable\n')
        self.assertEqual(client.get('/movie-search').status_code,404)
        self.assertEqual(self.feature_app(config_file=config).test_client().get('/').status_code,200)
        for text in ['application_features: [Movie Search]', 'application_features:\n  Movie Search: Maybe',
                     'application_features:\n  Movie Search: Enable\n  Movie Search: Disable',
                     'application_features:\n  Unknown Feature: Enable', 'other: {}', 'application_features: [']:
            config.write_text(text)
            with self.subTest(text=text),self.assertRaises(ValueError):self.feature_app(config_file=config)
        with self.assertRaises(ValueError):self.feature_app(config_file=config.with_name('missing.yaml'))


    def test_validation_and_same_cast_member(self):
        for val in ['abc','NaN','Infinity','-1','11']:
            self.assertEqual(self.client.get('/movie-search?min_rating='+val).status_code,400)
        self.assertEqual(self.client.get('/movie-search?min_rating=8&max_rating=7').status_code,400)
        self.assertEqual(self.client.get('/movie-search?min_budget=-1').status_code,400)
        self.assertEqual(self.client.get('/api/connections?start=10000&end=10').status_code,400)
        self.assertEqual(self.client.get('/movie-search?actor_id=10&character=Villain').status_code,200)
        self.assertIn(b'0 matches',self.client.get('/movie-search?actor_id=10&character=Villain').data)
        self.assertIn(b'1 matches',self.client.get('/movie-search?actor_id=10&character=Hero').data)
        self.assertEqual(len(self.client.get('/api/actors?q=Same').json['actors']),2)

    def test_independent_sort_field_and_direction(self):
        with db.connection(self.path) as c:
            for mid,title,budget,revenue,rating,votes in [(20,'Zebra',10_000_000,5_000_000,7.5,500),
                    (21,'alpha',20_000_000,8_000_000,8,200),(22,'Beta',30_000_000,9_000_000,9,100)]:
                title='Sort fixture '+title
                c.execute('INSERT INTO films(id,title) VALUES(?,?)',(mid,title))
                c.execute('''INSERT INTO film_values(movie_id,source,title,budget,revenue,vote_average,vote_count,signature)
                    VALUES(?,'tmdb',?,?,?,?,?,?)''',(mid,title,budget,revenue,rating,votes,str(mid)))
            ascending={'rating':[20,21,22],'title':[21,22,20],'budget':[20,21,22],'revenue':[20,21,22],
                'votes':[22,21,20],'revenue_minus_budget':[22,21,20],'shortfall':[20,21,22],
                'roi':[22,21,20],'gem_score':[20,21,22]}
            for page,fields in validation.SORT_FIELDS.items():
                for field in fields:
                    for direction in ('asc','desc'):
                        with self.subTest(page=page,field=field,direction=direction):
                            f=validation.query(dict(title='Sort fixture',source='tmdb',sort_by=field,sort_order=direction),page,c)
                            result=db.query_movies(c,page,f)
                            expected=ascending[field] if direction=='asc' else ascending[field][::-1]
                            self.assertEqual([r['id'] for r in result['rows']],expected)
                            self.assertEqual(result['total'],3)
            # Missing and ambiguous metrics remain last in either direction under single source.
            for direction,expected in [('asc',[1,3,2,4]),('desc',[3,1,2,4])]:
                f=validation.query(dict(source='movies',sort_by='rating',sort_order=direction),'index',c)
                result=db.query_movies(c,'index',f)
                self.assertEqual([r['id'] for r in result['rows'] if r['id']<20],expected)
            # Default Combined mode picks a coherent single source per movie.
            f=validation.query(dict(sort_by='rating',sort_order='asc'),'index',c)
            self.assertEqual([r['id'] for r in db.query_movies(c,'index',f)['rows'] if r['id']<20],[1,2,3,4])
            # Title sorting includes movies missing from the selected source.
            c.execute("INSERT INTO films VALUES(23,'Sort fixture Absent')")
            f=validation.query(dict(title='Sort fixture',source='tmdb',sort_by='title',sort_order='asc'),'index',c)
            self.assertEqual([r['id'] for r in db.query_movies(c,'index',f)['rows']],[23,21,22,20])
        for url in ['/movie-search?sort_by=rating&sort_order=asc','/hidden-gems?sort_by=rating&sort_order=asc',
                    '/bombs?sort_by=budget&sort_order=asc']:
            page=self.client.get(url)
            self.assertEqual(page.status_code,200)
            self.assertIn(b'<label for="sort_by">Sort by</label>',page.data)
            self.assertIn(b'<option value="asc" selected>Ascending</option>',page.data)
            self.assertNotIn(b'<option value="net_loss_desc"',page.data)
        for url in ['/movie-search?sort_by=not-a-column','/movie-search?sort_order=DROP%20TABLE%20films','/bombs?sort_by=gem_score',
                    '/hidden-gems?sort_order=up','/movie-search?sort_order=']:
            self.assertEqual(self.client.get(url).status_code,400)

    def test_sort_pagination_and_legacy_urls(self):
        with db.connection(self.path) as c:
            for mid in range(100,155):
                c.execute("INSERT INTO films(id,title) VALUES(?,'Page fixture')",(mid,))
                c.execute('''INSERT INTO film_values(movie_id,source,title,vote_average,vote_count,signature)
                    VALUES(?,'tmdb','Page fixture',8,100,?)''',(mid,str(mid)))
            for direction in ('asc','desc'):
                pages=[]
                for page in (1,2):
                    f=validation.query(dict(title='Page fixture',source='tmdb',sort_by='rating',sort_order=direction,page=page),'index',c)
                    result=db.query_movies(c,'index',f)
                    self.assertEqual(result['total'],55)
                    pages.extend(r['id'] for r in result['rows'])
                self.assertEqual(pages,list(range(100,155)))
            for legacy,(field,direction) in validation.LEGACY_SORTS.items():
                page=next(p for p,fields in validation.SORT_FIELDS.items() if field in fields)
                f=validation.query({'sort_by':legacy},page,c)
                self.assertEqual((f['sort_by'],f['sort_order']),(field,direction))

    def test_analytics_source_coherence(self):
        with db.connection(self.path) as c:
            f=validation.query({},'gems',c);r=db.query_movies(c,'gems',f)
            self.assertEqual(f['source'],'both')
            self.assertEqual(r['total'],db.stats(c,'both')['gems'])
            self.assertEqual([x['id'] for x in r['rows']],[2,1])
            f_movies=validation.query({'source':'movies'},'gems',c);r_movies=db.query_movies(c,'gems',f_movies)
            self.assertEqual(r_movies['total'],db.stats(c,'movies')['gems'])
            self.assertEqual([x['id'] for x in r_movies['rows']],[1])
            f=validation.query({'min_rating':'7.6','source':'movies'},'index',c)
            self.assertEqual(db.query_movies(c,'index',f)['total'],1) # Only movie 3; movie 2 ambiguous, movie 4 missing.
            f=validation.query({'min_rating':'7.6','source':'tmdb'},'index',c)
            self.assertEqual(db.query_movies(c,'index',f)['total'],4)
            bombs=db.query_movies(c,'bombs',validation.query({},'bombs',c))
            self.assertEqual(bombs['summary']['total_shortfall'],5000000)

    def dashboard_payload(self,response):
        marker='<script id="dashboard-data" type="application/json">'
        return json.loads(response.data.decode().split(marker,1)[1].split('</script>',1)[0])

    def test_dashboard_source_metrics_and_feature_flags(self):
        data=self.dashboard_payload(self.client.get('/movie-search'))
        self.assertEqual(data['defaults'],['movies','actors','gems','bombs'])
        metrics={m['id']:m for m in data['metrics']}
        self.assertEqual(metrics['movies']['value'],4)
        self.assertEqual(metrics['gems']['value'],2)
        self.assertEqual(metrics['average_rating']['value'],8.375)
        self.assertEqual(metrics['average_budget']['value'],5_500_000)
        self.assertEqual(metrics['total_revenue']['value'],7_000_000)
        self.assertIn('Combined sources',metrics['average_rating']['scope'])
        movies_only=self.dashboard_payload(self.client.get('/movie-search?source=movies'))
        movies_metrics={m['id']:m for m in movies_only['metrics']}
        self.assertEqual(movies_metrics['gems']['value'],1)
        self.assertEqual(movies_metrics['average_rating']['value'],8.25)
        self.assertEqual(movies_metrics['average_budget']['value'],10_000_000)
        self.assertEqual(movies_metrics['total_revenue']['value'],5_000_000)
        tmdb=self.dashboard_payload(self.client.get('/movie-search?source=tmdb'))
        selected={m['id']:m for m in tmdb['metrics']}
        self.assertEqual(selected['average_rating']['value'],8.5)
        self.assertEqual(selected['average_budget']['value'],5_500_000)
        self.assertEqual(selected['total_revenue']['value'],7_000_000)
        self.assertIn('TMDB 5000',selected['average_rating']['scope'])
        self.assertIn('all sources',selected['movies']['scope'])
        empty=self.dashboard_payload(self.client.get('/movie-search?title=NotInFixture'))
        empty_metrics={m['id']:m for m in empty['metrics']}
        self.assertEqual(empty_metrics['matches']['display'],'0')
        self.assertEqual(empty_metrics['average_rating']['display'],'—')
        self.assertEqual(empty_metrics['shortfall']['display'],'$0')
        disabled=self.feature_app({'dashboard':False}).test_client()
        for path in ['/','/hidden-gems','/bombs']:
            self.assertNotIn(b'id="dashboard-data"',disabled.get(path).data)
        hidden=self.feature_app({'hidden_gems':False,'box_office':False}).test_client()
        flags_data=self.dashboard_payload(hidden.get('/movie-search'))
        available={m['id'] for m in flags_data['metrics']}
        self.assertTrue({'gems','bombs','shortfall'}.isdisjoint(available))
        self.assertTrue(set(flags_data['defaults'])<=available)

    def test_dashboard_totals_cover_all_result_pages(self):
        with db.connection(self.path) as c:
            for mid in range(100,155):
                c.execute("INSERT INTO films(id,title) VALUES(?,'Dashboard fixture')",(mid,))
                c.execute('''INSERT INTO film_values(movie_id,source,title,budget,revenue,vote_average,vote_count,signature)
                    VALUES(?,'tmdb','Dashboard fixture',20000000,10000000,8,100,?)''',(mid,str(mid)))
        for page in (1,2,3):
            data=self.dashboard_payload(self.client.get(f'/bombs?source=tmdb&page={page}'))
            self.assertEqual(data['defaults'],['matches','shortfall','avg_roi'])
            values={m['id']:m['value'] for m in data['metrics']}
            self.assertEqual(values['matches'],56)
            self.assertEqual(values['shortfall'],555_000_000)
            self.assertEqual(values['avg_roi'],-50)
        gems=self.dashboard_payload(self.client.get('/hidden-gems?source=tmdb'))
        self.assertEqual(gems['defaults'],['matches','average_rating','average_budget'])

    def test_compact_sources_and_cast_previews(self):
        with db.connection(self.path) as c:
            self.assertEqual([p['id'] for p in db.cast_preview(c,1,'movies')],[10,11])
            c.execute("UPDATE film_values SET vote_count=101 WHERE movie_id=3 AND source='tmdb'")
            result=db.query_movies(c,'index',validation.query({'title':"Apostrophe"},'index',c))
            self.assertEqual([p['id'] for p in result['rows'][0]['cast_preview']],[10,11])
            self.assertEqual(result['rows'][0]['genres'][0]['name'],'Drama')
        listing=self.client.get('/movie-search?title=No+known+budget')
        self.assertIn(b'class="source-peek"',listing.data)
        self.assertNotIn(b'Values differ: vote count',listing.data)
        comparison=self.client.get('/source-differences?title=No+known+budget&field=vote_count')
        self.assertIn(b'Values differ: vote count',comparison.data)
        self.assertIn(b'101 votes',comparison.data)


    def test_distance_statistics_exact_component_and_limits(self):
        # Chain reaches beyond six; movies are visited once even with cycles/duplicate roles.
        a={i:[] for i in range(1,10)};m={}
        for i in range(1,8):
            m[i]=[i,i+1];a[i].append(i);a[i+1].append(i)
        m[20]=[1,2];a[1].append(20);a[2].append(20)
        r=graph.distance_distribution(a,m,1,9)
        self.assertEqual(r['connected'],7)
        self.assertEqual(r['disconnected'],1)
        self.assertEqual(r['average'],4)
        self.assertEqual(r['maximum'],7)
        self.assertEqual(r['within_six'],6)
        self.assertEqual(r['beyond_six'],1)
        self.assertEqual(r['farthest_actor'],8)
        self.assertEqual(r['farthest_count'],1)
        self.assertEqual(r['farthest_path'][0],('actor',1))
        self.assertEqual(r['farthest_path'][-1],('actor',8))
        self.assertEqual(len(r['farthest_path']),15)
        tied=graph.distance_distribution({1:[1],2:[1],3:[1]},{1:[1,2,3]},1,3)
        self.assertEqual((tied['maximum'],tied['farthest_actor'],tied['farthest_count']),(1,2,2))
        self.assertEqual(sum(x['actors'] for x in r['distribution']),7)
        isolated=graph.distance_distribution(a,m,9,9)
        self.assertEqual((isolated['connected'],isolated['disconnected']),(0,8))
        self.assertIsNone(isolated['average']);self.assertIsNone(isolated['maximum'])
        interrupted=graph.distance_distribution(a,m,1,9,seconds=-1)
        self.assertEqual(interrupted['status'],'interrupted')
        for key in ('disconnected','average','connected'):self.assertIsNone(interrupted[key])

    def test_actor_statistics_endpoint_cache_sources_and_features(self):
        url='/api/actor-statistics?start=10'
        r=self.client.get(url)
        self.assertEqual(r.status_code,200)
        data=r.json
        self.assertEqual((data['connected'],data['disconnected'],data['average']),(2,0,1.5))
        self.assertEqual(data['distribution'],[dict(degrees=1,actors=1),dict(degrees=2,actors=1)])
        self.assertEqual(data['farthest_path'][-1]['label'],'Third Actor')
        self.assertEqual(len(data['farthest_path']),5)
        self.assertTrue(self.client.get(url).json['cached'])
        with db.connection(self.path) as c:
            c.execute("INSERT INTO people(id,name) VALUES(99,'Isolated')")
            c.execute("DELETE FROM cast_roles WHERE movie_id=2 AND actor_id=12 AND source='movies'")
            db.bump_version(c)
        revised=self.client.get(url+'&source=movies').json
        self.assertFalse(revised['cached'])
        self.assertEqual((revised['connected'],revised['disconnected']),(1,2))
        self.assertNotEqual(revised['catalog_version'],data['catalog_version'])
        self.assertEqual(self.client.get(url+'&source=tmdb').json['connected'],2)
        alone=self.client.get('/api/actor-statistics?start=99').json
        self.assertEqual((alone['connected'],alone['disconnected']),(0,3))
        self.assertIsNone(alone['average'])
        for args in ('','?start=NaN','?start=10000','?start=10&source=invalid'):
            self.assertEqual(self.client.get('/api/actor-statistics'+args).status_code,400)
        disabled=self.feature_app({'six_degrees':False}).test_client()
        self.assertEqual(disabled.get(url).status_code,404)
        no_cards=self.feature_app({'dashboard':False}).test_client().get('/six-degrees?start=10')
        self.assertNotIn(b'id="dashboard-data"',no_cards.data)
        self.assertIn(b'id="distance-chart"',no_cards.data)
        page=self.client.get('/six-degrees?start=10')
        self.assertEqual(self.dashboard_payload(page)['page'],'degrees')
        self.assertIn(b'distances.js',page.data)

    def test_difference_dashboard_full_set_and_vote_only(self):
        with db.connection(self.path) as c:
            for i in range(100,130):
                c.execute('INSERT INTO films(id,title) VALUES(?,?)',(i,'Vote only '+str(i)))
                for source,votes in [('movies',100),('tmdb',200)]:
                    c.execute('INSERT INTO film_values(movie_id,source,title,budget,revenue,vote_average,vote_count,signature) VALUES(?,?,?,?,?,?,?,?)',
                              (i,source,'Vote only '+str(i),1,2,8,votes,'test'))
        for page in (1,2):
            payload=self.dashboard_payload(self.client.get('/source-differences?page='+str(page)))
            metrics={m['id']:m['value'] for m in payload['metrics']}
            self.assertEqual((metrics['matches'],metrics['substantive'],metrics['votes_only']),(32,2,30))
            self.assertEqual(metrics['vote_average'],2)
        filtered=self.dashboard_payload(self.client.get('/source-differences?field=vote_average'))
        self.assertEqual({m['id']:m['value'] for m in filtered['metrics']}['votes_only'],0)
        empty=self.dashboard_payload(self.client.get('/source-differences?title=NotInFixture'))
        self.assertTrue(all(m['value']==0 for m in empty['metrics']))
        disabled=self.feature_app({'dashboard':False}).test_client()
        self.assertNotIn(b'id="dashboard-data"',disabled.get('/source-differences').data)

    def test_graph_paths_limits_and_invalidation(self):
        result=self.client.get('/api/connections?start=10&end=12').json
        self.assertEqual(result['status'],'found');self.assertEqual(result['degrees'],2)
        self.assertEqual([x['entity_id'] for x in result['path']],[10,1,11,2,12])
        self.assertEqual(self.client.get('/api/connections?start=10&end=10').json['status'],'same_actor')
        with db.connection(self.path) as c:
            c.execute("INSERT INTO people VALUES(99,'Isolated')")
            db.bump_version(c)
        self.assertEqual(self.client.get('/api/connections?start=10&end=99').json['status'],'no_path')
        with db.connection(self.path) as c:
            c.execute('DELETE FROM films WHERE id=1');db.bump_version(c)
        self.assertEqual(self.client.get('/api/connections?start=10&end=12').json['status'],'no_path')
        self.assertEqual(graph.shortest({1:[1]},{1:[1,2]},1,2,seconds=-1)[0],'interrupted')
        a={i:[] for i in range(1,9)};m={i:[i,i+1] for i in range(1,8)}
        for mid,actors in m.items():
            for actor in actors:a[actor].append(mid)
        self.assertEqual(graph.shortest(a,m,1,7)[0],'found')
        self.assertEqual(graph.shortest(a,m,1,8)[0],'no_path')

    def test_rebuild_backup_and_failure_rollback(self):
        with db.connection(self.path) as c:old=db.version(c)
        with self.assertRaises(ValueError):run_ingestion(self.root/'missing','both',db_path=self.path)
        with db.connection(self.path) as c:self.assertEqual(db.version(c),old)
        report=run_ingestion(self.root,'both',db_path=self.path)
        self.assertTrue(Path(report['backup']).exists())
        with db.connection(self.path) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM films').fetchone()[0],4)
        with db.connection(report['backup']) as c:self.assertEqual(db.version(c),old)
        stage=Path(self.temp_case.name)/'bad.db';stage_catalog(stage,'both',self.root)
        # A staging schema failure occurs after replacement starts; the transaction must roll back.
        with db.connection(stage) as c:c.execute('DROP TABLE cast_roles')
        with db.connection(self.path) as c:before=db.version(c)
        with self.assertRaises(sqlite3.Error):activate(stage,self.path)
        with db.connection(self.path) as c:
            self.assertEqual(db.version(c),before)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM films').fetchone()[0],4)

    def test_graph_render_limit_does_not_limit_shortest_path(self):
        with db.connection(self.path) as c:
            c.executemany('INSERT INTO people VALUES(?,?)',[(i,'Extra '+str(i)) for i in range(1000,1400)])
            c.executemany("INSERT INTO cast_roles(movie_id,actor_id,role,source) VALUES(1,?,'Crowd','movies')",[(i,) for i in range(1000,1400)])
            db.bump_version(c)
        r=self.client.get('/api/neighborhood?start=10&end=12&depth=3').json
        self.assertEqual(r['degrees'],2);self.assertTrue(r['truncated'])
        self.assertLessEqual(len(r['nodes']),300);self.assertLessEqual(len(r['edges']),1000)
        self.assertTrue(all(item['id'] in {n['data']['id'] for n in r['nodes']} for item in r['path']))

    def test_incremental_node_expansion(self):
        r=self.client.get('/api/expand-node?node=actor:11').json
        self.assertEqual(r['node'],'actor:11');self.assertEqual(r['total'],2)
        self.assertEqual({n['data']['id'] for n in r['nodes']},{'actor:11','movie:1','movie:2'})
        self.assertEqual(len(r['edges']),2)
        r=self.client.get('/api/expand-node?node=movie:1&limit=1').json
        self.assertEqual(r['total'],2);self.assertTrue(r['has_more']);self.assertEqual(r['next_offset'],1)
        r2=self.client.get('/api/expand-node?node=movie:1&limit=1&offset=1').json
        self.assertFalse(r2['has_more'])
        self.assertNotEqual(r['edges'][0]['data']['source'],r2['edges'][0]['data']['source'])
        # All roles and source labels survive, without duplicating a movie/actor edge.
        r=self.client.get('/api/expand-node?node=movie:1&source=movies').json
        edge=next(e['data'] for e in r['edges'] if e['data']['source']=='actor:10')
        self.assertEqual({x['role'] for x in edge['details']},{'Hero','Narrator'})
        self.assertTrue(all(x['source']=='movies' for x in edge['details']))
        for args,code in [('node=wrong:1',400),('node=actor:abc',400),('node=actor:9999',404),
                          ('node=actor:10&offset=-1',400),('node=actor:10&limit=16',400),
                          ('node=actor:10&catalog_version=old',409)]:
            with self.subTest(args=args):self.assertEqual(self.client.get('/api/expand-node?'+args).status_code,code)
        with db.connection(self.path) as c:
            c.execute('DELETE FROM films WHERE id=1');db.bump_version(c)
        self.assertEqual(self.client.get('/api/expand-node?node=movie:1').status_code,404)
        self.assertEqual(self.client.get('/api/expand-node?node=actor:10').json['total'],0)

    def test_incremental_expansion_is_bounded_and_source_specific(self):
        with db.connection(self.path) as c:
            c.executemany('INSERT INTO people VALUES(?,?)',[(i,'Extra '+str(i)) for i in range(1000,1040)])
            c.executemany("INSERT INTO cast_roles(movie_id,actor_id,role,source) VALUES(1,?,'Crowd','movies')",[(i,) for i in range(1000,1040)])
            db.bump_version(c)
        r=self.client.get('/api/expand-node?node=movie:1&source=movies').json
        self.assertEqual(len(r['nodes']),16);self.assertEqual(len(r['edges']),15)
        self.assertEqual(r['total'],42);self.assertTrue(r['has_more'])
        r=self.client.get('/api/expand-node?node=movie:1&source=tmdb').json
        self.assertEqual(r['total'],2)
        self.assertTrue(all('actor:1000'!=n['data']['id'] for n in r['nodes']))


    def test_transactions_close_commit_and_rollback(self):
        with db.connection(self.path) as c:conn=c;c.execute("INSERT INTO people VALUES(50,'Closed')")
        with self.assertRaises(sqlite3.ProgrammingError):conn.execute('SELECT 1')
        with self.assertRaises(RuntimeError):
            with db.connection(self.path) as c:
                conn=c;c.execute("INSERT INTO people VALUES(51,'Rollback')");raise RuntimeError()
        with self.assertRaises(sqlite3.ProgrammingError):conn.execute('SELECT 1')
        with db.connection(self.path) as c:self.assertFalse(c.execute('SELECT 1 FROM people WHERE id=51').fetchone())

    def test_removed_routes_and_minimal_schema(self):
        for url in ['/login','/register','/logout','/password','/my-searches','/my-searches/1/open',
                    '/my-searches/1','/imports','/movie/new','/movie/1/edit','/movie/1/delete',
                    '/movie/1/genres','/movie/1/cast/add','/movie/1/cast/remove','/source-record/1']:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code,404)
                self.assertEqual(self.client.post(url).status_code,404)
        with db.connection(self.path) as c:
            tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(tables,set(db.CATALOG_TABLES))
        for url in ['/','/movie/1','/six-degrees']:
            page=self.client.get(url)
            for label in [b'Log in',b'My Searches',b'Local override',b'Original rows and provenance',b'Admin actions']:
                self.assertNotIn(label,page.data)
        self.assertIn(b'Source Differences',self.client.get('/movie-search').data)

    def test_source_missing_values_and_constraints(self):
        with db.connection(self.path) as c:
            c.execute("UPDATE film_values SET revenue=NULL WHERE movie_id=3 AND source='tmdb'")
            c.execute("UPDATE film_values SET revenue=0 WHERE movie_id=3 AND source='movies'")
            f=validation.query({'title':'No known budget','field':'revenue'},'differences',c)
            self.assertEqual(db.difference_rows(c,f)['total'],1)
            for column,value in [('budget',-1),('revenue',-1),('vote_count',-1),('vote_average',11)]:
                with self.subTest(column=column),self.assertRaises(sqlite3.IntegrityError):
                    c.execute('UPDATE film_values SET '+column+'=? WHERE movie_id=3',(value,))

    def test_legacy_schema_migration_and_rollback(self):
        legacy=Path(self.temp_case.name)/'legacy.db'
        schema=(Path(__file__).parent/'fixtures'/'legacy_schema.sql').read_text()
        with db.connection(legacy) as c:
            c.executescript(schema)
            c.execute("INSERT INTO catalog_meta VALUES('version','legacy-version')")
            c.execute("INSERT INTO films VALUES(999,'Old catalog',1)")
            c.execute("INSERT INTO people VALUES(100,'Old actor')")
            c.execute("INSERT INTO cast_roles VALUES(999,100,'Old role','movies')")
            c.execute("INSERT INTO users(id,username,display_name,password_hash) VALUES(1,'old','Old','unused')")
            c.execute("INSERT INTO saved_queries(user_id,name,page_type,spec,catalog_version) VALUES(1,'Old save','index','{}','old')")
            c.execute("INSERT INTO edit_history(movie_id,user_id,action,details) VALUES(999,1,'edit','{}')")
        old_client=create_app(dict(TESTING=True,DATABASE=str(legacy),FEATURE_CONFIG=str(self.feature_config))).test_client()
        self.assertEqual(old_client.get('/').status_code,503)
        with self.assertRaises(ValueError):db.init_db(legacy)
        # Failure after dropping old tables must restore both old schema and data.
        stage=Path(self.temp_case.name)/'broken-stage.db'
        stage_catalog(stage,'both',self.root)
        with db.connection(stage) as c:c.execute('DROP TABLE cast_roles')
        with self.assertRaises(sqlite3.Error):activate(stage,legacy)
        with db.connection(legacy) as c:
            self.assertEqual(db.version(c),'legacy-version')
            self.assertEqual(c.execute('SELECT hidden FROM films WHERE id=999').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM saved_queries').fetchone()[0],1)
        report=run_ingestion(self.root,'both',db_path=legacy)
        with db.connection(report['backup']) as c:
            self.assertEqual(db.version(c),'legacy-version')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM users').fetchone()[0],1)
        with db.connection(legacy) as c:
            self.assertEqual({r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")},set(db.CATALOG_TABLES))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM films').fetchone()[0],4)
            self.assertFalse(c.execute('PRAGMA foreign_key_check').fetchall())
        client=create_app(dict(TESTING=True,DATABASE=str(legacy),FEATURE_CONFIG=str(self.feature_config))).test_client()
        self.assertEqual(client.get('/source-differences').status_code,200)

    def manual_post(self, **fields):
        self.client.get('/manual-entry')
        with self.client.session_transaction() as session:token=session['csrf']
        return self.client.post('/manual-entry', data={'csrf_token':token, **fields})

    def test_utility_menu_and_feature_switches(self):
        client=self.feature_app({'source_differences':False}).test_client()
        page=client.get('/movie-search').data
        self.assertIn(b'id="site-menu"',page)
        self.assertIn(b'Navigation menu',page)
        self.assertNotIn(b'Source Differences',page)
        self.assertNotIn(b'Disabled',page)
        self.assertNotIn(b'href="/source-differences"',page)
        for url in ['/sql-search','/manual-entry']:
            self.assertEqual(client.get(url).status_code,200)
        self.assertEqual(page.count(b'href="/sql-search"'),1)
        disabled=self.feature_app({'sql_search':False,'manual_entry':False,'knowledge_graph':False}).test_client()
        disabled_page=disabled.get('/movie-search').data
        for label in [b'SQL Search',b'Manual Entry',b'Build your own knowledge graph',b'Disabled']:
            self.assertNotIn(label,disabled_page)
        for url in ['/sql-search','/manual-entry']:
            self.assertEqual(disabled.get(url).status_code,404)
            self.assertEqual(disabled.post(url).status_code,404)

    def test_sql_search_read_queries_and_rendering(self):
        for sql in [example['sql'] for example in EXAMPLES] + ['SELECT COUNT(*) AS movies FROM films',
                    'WITH selected AS (SELECT * FROM films) SELECT title FROM selected ORDER BY id',
                    'SELECT f.title,p.name FROM films f JOIN cast_roles cr ON cr.movie_id=f.id JOIN people p ON p.id=cr.actor_id',
                    "SELECT NULL AS a, '<script>alert(1)</script>' AS a"]:
            with self.subTest(sql=sql):
                response=self.client.post('/sql-search',data={'sql':sql})
                self.assertEqual(response.status_code,200)
                self.assertIn(b'Results',response.data)
        self.assertIn(b'&lt;script&gt;',response.data)
        self.assertNotIn(b'<script>alert(1)</script>',response.data)
        response=self.client.post('/sql-search',data={'sql':'WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<510) SELECT x FROM n'})
        self.assertIn(b'500 rows shown',response.data)
        self.assertIn(b'More rows available',response.data)
        self.assertEqual(self.client.post('/sql-search',data={'sql':'SELECT * FROM nonexistent'}).status_code,400)

    def test_sql_search_cannot_write_or_attach(self):
        with db.connection(self.path) as c:before=db.version(c)
        attached=Path(self.temp_case.name)/'forbidden.db'
        for sql in ["INSERT INTO films(id,title) VALUES(999,'Injected')", 'DELETE FROM films',
                    "UPDATE films SET title='Injected'", 'DROP TABLE films', 'CREATE TABLE injected(id)',
                    'PRAGMA user_version=999', 'PRAGMA query_only=OFF',
                    "ATTACH DATABASE '"+str(attached)+"' AS injected", 'BEGIN',
                    'SELECT 1; DELETE FROM films', "SELECT load_extension('anything')", 'EXPLAIN DELETE FROM films']:
            with self.subTest(sql=sql):
                self.assertEqual(self.client.post('/sql-search',data={'sql':sql}).status_code,400)
        self.assertFalse(attached.exists())
        with db.connection(self.path) as c:
            self.assertEqual(db.version(c),before)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM films').fetchone()[0],4)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0],0)

    def test_sql_search_times_out(self):
        response=self.client.post('/sql-search',data={'sql':'WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n) SELECT SUM(x) FROM n'})
        self.assertEqual(response.status_code,400)
        self.assertIn(b'interrupted',response.data)

    def test_manual_entry_movie_cast_genres_and_graph(self):
        with db.connection(self.path) as c:before=db.version(c)
        response=self.manual_post(title="Manual's Movie",budget='100',revenue='200',vote_average='8.5',vote_count='100',
                                  actor_id=['10',''],actor_name=['','New Actor'],role=['Hero','Narrator'],genre_ids=['18'])
        self.assertEqual(response.status_code,303)
        with db.connection(self.path) as c:
            mid=c.execute("SELECT movie_id FROM film_values WHERE source='manual'").fetchone()[0]
            self.assertLess(mid,0)
            aid=c.execute("SELECT id FROM people WHERE name='New Actor'").fetchone()[0]
            self.assertLess(aid,0)
            self.assertNotEqual(db.version(c),before)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0],len(db.CATALOG_TABLES))
            self.assertFalse(c.execute('PRAGMA foreign_key_check').fetchall())
        self.assertIn(b'Manual entries',self.client.get(response.location).data)
        self.assertIn(b'Manual&#39;s Movie',self.client.get('/movie-search?source=manual&min_rating=8').data)
        result=self.client.get(f'/api/connections?start=10&end={aid}&source=manual').json
        self.assertEqual((result['status'],result['degrees']),('found',1))
        self.assertIn(b"1 matches",self.client.get('/movie-search?source=manual&genre_id=18&min_rating=0').data)

    def test_manual_values_preserve_existing_sources(self):
        with db.connection(self.path) as c:original=[tuple(r) for r in c.execute('SELECT * FROM film_values WHERE movie_id=1')]
        response=self.manual_post(movie_id='1',title='My title',vote_average='9')
        self.assertEqual(response.status_code,303)
        with db.connection(self.path) as c:
            self.assertEqual([tuple(r) for r in c.execute("SELECT * FROM film_values WHERE movie_id=1 AND source!='manual'")],original)
            manual=dict(c.execute("SELECT * FROM film_values WHERE movie_id=1 AND source='manual'").fetchone())
            self.assertIsNone(manual['budget'])
            self.assertEqual(c.execute('SELECT title FROM films WHERE id=1').fetchone()[0],"Apostrophe's Movie")
        self.assertIn(b'My title',self.client.get('/source-differences').data)
        self.assertEqual(self.manual_post(movie_id='1',title='Duplicate').status_code,400)

    def test_manual_entry_rejects_invalid_data_without_partial_writes(self):
        with db.connection(self.path) as c:before=db.version(c)
        for fields in [dict(title=''),dict(title='Bad',budget='-1'),dict(title='Bad',vote_average='11'),
                       dict(title='Bad',vote_count='NaN'),dict(title='Bad',movie_id='999999'),
                       dict(title='Bad',genre_ids=['9999']),
                       dict(title='Bad',actor_id=['99999'],actor_name=[''],role=['Role']),
                       dict(title='Bad',actor_id=['10'],actor_name=['Both'],role=['Role'])]:
            with self.subTest(fields=fields):self.assertEqual(self.manual_post(**fields).status_code,400)
        self.assertEqual(self.client.post('/manual-entry',data={'title':'No token'}).status_code,400)
        self.assertEqual(self.client.post('/manual-entry',data={'csrf_token':'é','title':'Bad token'}).status_code,400)
        with db.connection(self.path) as c:
            self.assertEqual(db.version(c),before)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM films').fetchone()[0],4)
            self.assertFalse(c.execute("SELECT 1 FROM film_values WHERE source='manual'").fetchone())

    def test_tmdb_media_enrichment_cache_and_rebuild_persistence(self):
        from src import tmdb_api
        detail = self.client.get('/movie/1')
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b'A test plot summary.', detail.data)
        self.assertIn(b'https://www.imdb.com/title/tt0114709/', detail.data)
        self.assertIn(b'https://image.tmdb.org/t/p/w500/poster1.jpg', detail.data)
        self.assertIn(b'TMDB API', detail.data)

        env_path = Path(self.temp_case.name) / '.env'
        env_path.write_text('TMDB_READ_TOKEN=demo-token\n')
        cache_dir = Path(self.temp_case.name) / 'TMDB API Cache'
        app = create_app(dict(TESTING=True, DATABASE=str(self.path), DATA_DIR=str(self.temp_case.name),
                              SECRET_KEY='test-secret', FEATURE_CONFIG=str(self.feature_config),
                              TMDB_ENV_FILE=str(env_path), TMDB_CACHE_DIR=str(cache_dir)))
        client = app.test_client()

        def fake_movie(movie_id, creds, include_credits=False):
            if int(movie_id) == 2:
                return {
                    'id': 2, 'title': 'Second', 'overview': 'API enriched summary.',
                    'tagline': 'Live tagline', 'release_date': '2020-01-15', 'runtime': 105,
                    'imdb_id': 'tt1234567', 'poster_path': '/api2.jpg', 'backdrop_path': '/bg2.jpg',
                    'homepage': 'https://second.example.com',
                    'budget': 5000000, 'revenue': 12000000, 'vote_average': 8.2, 'vote_count': 500,
                    'genres': [{'id': 18, 'name': 'Drama'}],
                    'videos': {'results': [{'site': 'YouTube', 'type': 'Trailer', 'official': True, 'key': 'dQw4w9WgXcQ'}]},
                }
            return {
                'id': 999001, 'title': 'Future Release', 'overview': 'Imported from TMDB feed.',
                'tagline': 'Brand new', 'release_date': '2026-06-01', 'runtime': 120,
                'imdb_id': 'tt9990001', 'poster_path': '/future.jpg', 'backdrop_path': None,
                'homepage': '', 'budget': 20000000, 'revenue': 85000000, 'vote_average': 8.4, 'vote_count': 1200,
                'genres': [{'id': 28, 'name': 'Action'}],
                'credits': {'cast': [{'id': 10, 'name': 'Same Name', 'character': 'Lead', 'order': 0}]},
                'videos': {'results': [{'site': 'YouTube', 'type': 'Trailer', 'official': True, 'key': 'abcDEF12345'}]},
            }

        def fake_list(feed, page, creds):
            return {'results': [{'id': 999001}]}

        with db.connection(self.path) as c:
            before_version = db.version(c)
        with patch.object(tmdb_api, 'fetch_movie', side_effect=fake_movie):
            enriched = client.get('/movie/2')
            self.assertEqual(enriched.status_code, 200)
            self.assertIn(b'API enriched summary.', enriched.data)
            self.assertIn(b'https://www.youtube.com/watch?v=dQw4w9WgXcQ', enriched.data)
            self.assertIn(b'https://www.imdb.com/title/tt1234567/', enriched.data)
        with db.connection(self.path) as c:
            self.assertEqual(db.version(c), before_version)
        self.assertTrue(tmdb_api.cache_file(cache_dir).is_file())

        client.get('/settings')
        with client.session_transaction() as session:
            token = session['csrf']
        with patch.object(tmdb_api, 'fetch_movie', side_effect=fake_movie), \
             patch.object(tmdb_api, 'fetch_movie_list', side_effect=fake_list):
            resp = client.post('/settings', data={'csrf_token': token, 'action': 'tmdb-import', 'feed': 'popular', 'pages': '1'})
            self.assertEqual(resp.status_code, 303)
        self.assertIn(b'Imported 1 movies from TMDB popular', client.get('/settings').data)
        self.assertIn(b'Future Release', client.get('/movie/999001').data)

        # Copy base CSVs into temp_case.name so run_ingestion rebuilds from CSV + TMDB API Cache CSV.
        import shutil
        for folder in ('TMDB 5000 Movie Dataset', 'The Movies Dataset'):
            shutil.copytree(self.root / folder, Path(self.temp_case.name) / folder)
        report = run_ingestion(Path(self.temp_case.name), 'both', db_path=self.path)
        self.assertEqual(report['movies'], 5)
        self.assertEqual(report['tmdb_api_cached'], 2)
        self.assertIn(b'API enriched summary.', client.get('/movie/2').data)
        self.assertIn(b'Future Release', client.get('/movie/999001').data)

    def test_tmdb_discover_sync_resume_and_background_job(self):
        from src import similarity, tmdb_api
        env_path = Path(self.temp_case.name) / '.env'
        env_path.write_text('TMDB_READ_TOKEN=demo-token\n')
        cache_dir = Path(self.temp_case.name) / 'TMDB API Cache'
        app = create_app(dict(TESTING=True, DATABASE=str(self.path), DATA_DIR=str(self.temp_case.name),
                              SECRET_KEY='test-secret', FEATURE_CONFIG=str(self.feature_config),
                              TMDB_ENV_FILE=str(env_path), TMDB_CACHE_DIR=str(cache_dir)))
        client = app.test_client()

        seen_discover = []
        fetch_calls = []

        def fake_discover(year, page, creds, min_votes=50):
            seen_discover.append((year, page, min_votes))
            if year == 2024 and page == 1:
                return {'total_pages': 1, 'results': [{'id': 777001}, {'id': 777002}]}
            if year == 2025 and page == 1:
                return {'total_pages': 1, 'results': [{'id': 777003}]}
            return {'total_pages': 1, 'results': []}

        def fake_movie(movie_id, creds, include_credits=False):
            fetch_calls.append(int(movie_id))
            return {
                'id': int(movie_id),
                'title': f'Discovered {movie_id}',
                'overview': f'Overview for {movie_id}',
                'release_date': '2024-05-01',
                'runtime': 110,
                'imdb_id': f'tt{movie_id}',
                'poster_path': f'/{movie_id}.jpg',
                'budget': 10000000,
                'revenue': 25000000,
                'vote_average': 7.8,
                'vote_count': 250,
                'genres': [{'id': 18, 'name': 'Drama'}],
                'credits': {'cast': [{'id': 10, 'name': 'Same Name', 'character': 'Star', 'order': 0}]},
                'videos': {'results': [{'site': 'YouTube', 'type': 'Trailer', 'official': True, 'key': 'xyz1234567'}]},
            }

        summary = tmdb_api.discover_sync(
            self.path, cache_dir, {'read_token': 'demo-token', 'api_key': None},
            from_year=2024, to_year=2025, min_votes=50, max_per_year=1,
            fetcher=fake_movie, discover_fetcher=fake_discover,
            rebuild_similarity_fn=similarity.build,
        )
        self.assertEqual(summary['state'], 'completed')
        self.assertEqual(summary['new_movies'], 2)
        self.assertEqual(summary['indexed_movies'], 6)
        self.assertEqual(seen_discover, [(2024, 1, 50), (2025, 1, 50)])
        self.assertEqual(sorted(fetch_calls), [777001, 777003])

        # Resuming with skip_cached=True skips the 2 already-cached movies and fetches only 777002.
        fetch_calls.clear()
        resumed = tmdb_api.discover_sync(
            self.path, cache_dir, {'read_token': 'demo-token', 'api_key': None},
            from_year=2024, to_year=2025, min_votes=50,
            fetcher=fake_movie, discover_fetcher=fake_discover,
        )
        self.assertEqual(resumed['skipped_cached'], 2)
        self.assertEqual(resumed['new_movies'], 1)
        self.assertEqual(fetch_calls, [777002])

        # Background job route validation and status polling.
        client.get('/settings')
        with client.session_transaction() as session:
            token = session['csrf']
        self.assertEqual(client.post('/settings', data={'csrf_token': token, 'action': 'tmdb-discover', 'from_year': '2025', 'to_year': '2024'}).status_code, 400)
        with patch.object(tmdb_api, 'discover_year_page', side_effect=fake_discover), \
             patch.object(tmdb_api, 'fetch_movie', side_effect=fake_movie):
            started = client.post('/settings', data={'csrf_token': token, 'action': 'tmdb-discover', 'from_year': '2024', 'to_year': '2025', 'min_votes': '50', 'skip_cached': 'yes'})
            self.assertEqual(started.status_code, 303)
            import time
            for _ in range(50):
                st = client.get('/api/settings/tmdb-sync-status').json
                if st['state'] != 'running':
                    break
                time.sleep(0.05)
            self.assertEqual(st['state'], 'completed')
            self.assertEqual(st['skipped_cached'], 3)
        refreshed_settings = client.get('/settings').data.decode()
        self.assertIn('1995–2024', refreshed_settings)
        self.assertIn('2024-05-01', refreshed_settings)

    def test_factory_does_not_initialize_database(self):
        path=Path(self.temp_case.name)/'nonexistent.db'
        app=create_app(dict(TESTING=True,DATABASE=str(path),SECRET_KEY='test'))
        self.assertFalse(path.exists());self.assertEqual(app.test_client().get('/').status_code,503)
        self.assertFalse(path.exists())

    def _build_director_catalog(self):
        root = Path(self.temp_case.name) / 'director_csv'
        root.mkdir()
        for source, folder, movie_name, credits_name in [
            ('tmdb', 'TMDB 5000 Movie Dataset', 'tmdb_5000_movies.csv', 'tmdb_5000_credits.csv'),
            ('movies', 'The Movies Dataset', 'movies_metadata.csv', 'credits.csv'),
        ]:
            path = root / folder
            path.mkdir()
            movies = [
                dict(id=101, title='Meet the Robinsons', budget=15000000, revenue=5000000, vote_average=7.8, vote_count=200,
                     genres=json.dumps([dict(id=16, name='Animation'), dict(id=10751, name='Family')])),
                dict(id=102, title='Meet the Deedles', budget=20000000, revenue=4000000, vote_average=6.1, vote_count=150,
                     genres=json.dumps([dict(id=16, name='Animation'), dict(id=10751, name='Family')])),
                dict(id=103, title='Chicken Little', budget=12000000, revenue=30000000, vote_average=7.6, vote_count=300,
                     genres=json.dumps([dict(id=16, name='Animation'), dict(id=10751, name='Family')])),
                dict(id=104, title='Solaris Odyssey', budget=10000000, revenue=25000000, vote_average=8.0, vote_count=500,
                     genres=json.dumps([dict(id=18, name='Drama')])),
            ]
            with (path / movie_name).open('w', newline='') as f:
                w = csv.DictWriter(f, fieldnames=list(movies[0]))
                w.writeheader()
                w.writerows(movies)
            key = 'movie_id' if source == 'tmdb' else 'id'
            credits_rows = [
                (101, [(201, 'Lead Actor', 'Hero')], [{'id': 301, 'name': 'Jane Director', 'job': 'Director'}, {'id': 399, 'name': 'Ignored Producer', 'job': 'Producer'}]),
                (102, [(202, 'Other Actor', 'Side')], [{'id': 302, 'name': 'Other Director', 'job': 'Director'}]),
                (103, [(201, 'Lead Actor', 'Star')], [{'id': 301, 'name': 'Jane Director', 'job': 'Director'}]),
                (104, [(203, 'Drama Actor', 'Captain')], [{'id': 301, 'name': 'Jane Director', 'job': 'Director'}]),
            ]
            with (path / credits_name).open('w', newline='') as f:
                w = csv.DictWriter(f, fieldnames=[key, 'cast', 'crew'])
                w.writeheader()
                for mid, cast_list, crew_list in credits_rows:
                    w.writerow({
                        key: mid,
                        'cast': json.dumps([dict(id=aid, name=aname, character=role) for aid, aname, role in cast_list]),
                        'crew': json.dumps(crew_list),
                    })
        db_path = Path(self.temp_case.name) / 'director.db'
        run_ingestion(root, 'both', db_path=db_path)
        app = create_app(dict(
            TESTING=True,
            DATABASE=str(db_path),
            DATA_DIR=str(root),
            SECRET_KEY='test-secret',
            FEATURE_CONFIG=str(self.feature_config),
            TMDB_ENV_FILE=str(root / 'missing.env'),
            TMDB_CACHE_DIR=str(self.temp_case.name),
        ))
        return db_path, app, app.test_client()

    def test_directors_ingestion_listings_detail_and_weighted_similarity(self):
        from src import similarity
        db_path, app, client = self._build_director_catalog()
        with db.connection(db_path) as c:
            self.assertEqual(c.execute('SELECT COUNT(DISTINCT director_id) FROM film_directors').fetchone()[0], 2)
            self.assertFalse(c.execute('SELECT 1 FROM people WHERE id=399').fetchone())
            self.assertEqual(db.stats(c, 'both')['directors'], 2)

        detail = client.get('/movie/101')
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b'Jane Director', detail.data)
        self.assertIn(b'Directed by', detail.data)

        for path in ['/movie-search?director=Jane', '/hidden-gems?director=Jane', '/bombs?director=Jane']:
            page = client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'Jane Director', page.data)
            self.assertIn(b'Meet the Robinsons', page.data)
        self.assertNotIn(b'Meet the Deedles', client.get('/movie-search?director=Jane').data)

        dir_suggestions = client.get('/api/actors?q=Jane&kind=director').json['actors']
        self.assertEqual([d['id'] for d in dir_suggestions], [301])

        self.assertEqual(similarity.build(db_path), 4)
        # Default weights (Genre=4, Cast=3, Director=3, Title=1) rank Chicken Little (103) above Meet the Deedles (102).
        rec_default = client.get('/api/similar-movies/recommend?movie_id=101').json
        self.assertEqual(rec_default['results'][0]['id'], 103)
        self.assertTrue(any('Dir. Jane Director' in r for r in rec_default['results'][0]['reasons']))

        # Emphasizing only Title (w_title=5, others=0) puts Meet the Deedles (102) first.
        rec_title = client.get('/api/similar-movies/recommend?movie_id=101&w_genre=0&w_actor=0&w_director=0&w_title=5').json
        self.assertEqual([r['id'] for r in rec_title['results']], [102])

        # Emphasizing only Director (w_director=5, others=0) connects 101 to 103 and 104 via Jane Director.
        rec_dir = client.get('/api/similar-movies/recommend?movie_id=101&w_genre=0&w_actor=0&w_director=5&w_title=0').json
        self.assertEqual({r['id'] for r in rec_dir['results']}, {103, 104})

        page = client.get('/similar-movies?movie_id=101')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'id="similar-weights-form"', page.data)
        self.assertIn(b'data-weight-slider="director"', page.data)

        for bad in ['w_title=-1', 'w_genre=10', 'w_actor=NaN']:
            self.assertEqual(client.get('/api/similar-movies/recommend?movie_id=101&' + bad).status_code, 400)

    def test_directors_in_knowledge_graph_degrees_manual_and_tmdb(self):
        from src import tmdb_api
        db_path, app, client = self._build_director_catalog()

        # Knowledge graph: director search, suggestions, expansion, and edge filtering.
        kg = '/api/knowledge-graph/'
        found = client.get(kg + 'search?kind=director&q=Jane').json
        self.assertEqual([r['id'] for r in found['results']], ['director:301'])
        sug = client.get(kg + 'suggestions?kind=movie&q=Jane').json['suggestions']
        self.assertIn({'kind': 'director', 'value': 'Jane Director'}, sug)
        view_movie = client.get(kg + 'view?node=movie:101&expand=movie:101').json
        self.assertIn('director:301', {n['data']['id'] for n in view_movie['nodes']})
        self.assertIn('director', {e['data']['kind'] for e in view_movie['edges']})
        view_dir = client.get(kg + 'view?node=director:301&expand=director:301&edge=director').json
        self.assertEqual({n['data']['id'] for n in view_dir['nodes']}, {'director:301', 'movie:101', 'movie:103', 'movie:104'})

        # Six Degrees: Drama Actor (203) connects to Lead Actor (201) via Jane Director (301) when network=all, not cast-only.
        deg_all = client.get('/api/connections?start=203&end=201').json
        self.assertEqual((deg_all['status'], deg_all['degrees']), ('found', 2))
        self.assertEqual([x['entity_id'] for x in deg_all['path']], [203, 104, 301, 101, 201])
        deg_cast = client.get('/api/connections?start=203&end=201&network=cast').json
        self.assertEqual(deg_cast['status'], 'no_path')
        deg_dir = client.get('/api/connections?start=301&end=301&network=director').json
        self.assertEqual(deg_dir['status'], 'same_actor')
        stats_dir = client.get('/api/actor-statistics?start=301&network=director').json
        self.assertEqual(stats_dir['direct_movies'], 3)

        # Manual Entry with director.
        client.get('/manual-entry')
        with client.session_transaction() as sess:
            token = sess['csrf']
        resp = client.post('/manual-entry', data={
            'csrf_token': token, 'title': 'Manual Director Film',
            'director_id': ['301', ''], 'director_name': ['', 'New Manual Director'],
        })
        self.assertEqual(resp.status_code, 303)
        detail_html = client.get(resp.location).data
        self.assertIn(b'Jane Director', detail_html)
        self.assertIn(b'New Manual Director', detail_html)
        self.assertEqual(client.post('/manual-entry', data={
            'csrf_token': token, 'title': 'Bad Dir', 'director_id': ['999999'], 'director_name': [''],
        }).status_code, 400)

        # TMDB API normalization, cache persistence, and director backfill.
        cache_dir = Path(self.temp_case.name) / 'tmdb_cache_dir'
        creds = {'read_token': 'demo', 'api_key': None}
        payload = {
            'id': 888001, 'title': 'API Directed Film', 'budget': 1000, 'revenue': 2000,
            'vote_average': 7.5, 'vote_count': 100, 'genres': [{'id': 18, 'name': 'Drama'}],
            'credits': {
                'cast': [{'id': 201, 'name': 'Lead Actor', 'character': 'Lead', 'order': 0}],
                'crew': [{'id': 901, 'name': 'API Director', 'job': 'Director'}, {'id': 902, 'name': 'Writer', 'job': 'Writer'}],
            },
            'videos': {'results': []},
        }
        with db.connection(db_path) as c:
            movie_norm, _ = tmdb_api.enrich_movie(c, cache_dir, 888001, creds, include_values=True, include_credits=True, fetcher=lambda *a, **kw: payload)
            self.assertEqual(movie_norm['directors'], [{'id': 901, 'name': 'API Director'}])
            self.assertTrue(c.execute("SELECT 1 FROM film_directors WHERE movie_id=888001 AND director_id=901 AND source='tmdb_api'").fetchone())
        # Insert an un-credited tmdb_api row and test backfill_directors.
        with db.connection(db_path) as c:
            c.execute("INSERT INTO films(id,title) VALUES(888002,'Missing Director Film')")
            c.execute("INSERT INTO film_values(movie_id,source,title,vote_count,signature) VALUES(888002,'tmdb_api','Missing Director Film',50,'sig')")
        summary = tmdb_api.backfill_directors(
            db_path, cache_dir, creds, limit=10,
            fetcher=lambda mid, *a, **kw: {**payload, 'id': int(mid), 'title': 'Missing Director Film'},
        )
        self.assertEqual(summary['updated'], 1)
        with db.connection(db_path) as c:
            self.assertTrue(c.execute("SELECT 1 FROM film_directors WHERE movie_id=888002 AND director_id=901 AND source='tmdb_api'").fetchone())

    def test_manual_entry_lookup_full_media_edit_and_confirmed_delete(self):
        # Title autocomplete and movie lookup APIs.
        self.assertEqual(self.client.get('/api/manual-entry/suggestions?q=A').json['movies'], [])
        suggestions = self.client.get('/api/manual-entry/suggestions?q=Apo').json['movies']
        self.assertEqual(suggestions[0]['id'], 1)
        self.assertEqual(suggestions[0]['title'], "Apostrophe's Movie")
        self.assertIn('Drama', suggestions[0]['genres'])

        lookup = self.client.get('/api/manual-entry/movie?movie_id=1')
        self.assertEqual(lookup.status_code, 200)
        movie = lookup.json['movie']
        self.assertEqual(movie['title'], "Apostrophe's Movie")
        self.assertEqual(movie['media']['overview'], 'A test plot summary.')
        self.assertEqual(movie['media']['imdb_id'], 'tt0114709')
        self.assertEqual(movie['media']['poster_path'], '/poster1.jpg')
        self.assertEqual(movie['media']['release_date'], '1995-11-22')
        self.assertEqual(movie['media']['runtime'], 81)
        self.assertEqual(movie['media']['tagline'], 'To infinity')
        self.assertEqual(movie['media']['homepage'], 'https://example.com')
        self.assertEqual(movie['genre_ids'], [18])
        self.assertGreaterEqual(len(movie['cast']), 2)
        self.assertEqual(self.client.get('/api/manual-entry/movie?movie_id=999999').status_code, 404)
        self.assertEqual(self.client.get('/api/manual-entry/movie?movie_id=abc').status_code, 400)

        # Detail page links to edit in Manual Entry when enabled.
        self.assertIn(b'/manual-entry?movie_id=1', self.client.get('/movie/1').data)
        disabled_manual = self.feature_app({'manual_entry': False}).test_client()
        self.assertNotIn(b'/manual-entry?movie_id=1', disabled_manual.get('/movie/1').data)

        # GET /manual-entry?movie_id=1 pre-populates edit form with existing data.
        prefilled = self.client.get('/manual-entry?movie_id=1')
        self.assertEqual(prefilled.status_code, 200)
        self.assertIn(b'value="edit"', prefilled.data)
        self.assertIn(b'A test plot summary.', prefilled.data)
        self.assertIn(b'tt0114709', prefilled.data)
        self.assertIn(b'Loaded: Same Name', prefilled.data)

        # Create a new movie with all media fields populated.
        created = self.manual_post(
            entry_mode='create',
            title='Full Media Film',
            budget='2500000',
            revenue='7500000',
            vote_average='8.7',
            vote_count='420',
            release_date='2025-07-04',
            runtime='118',
            imdb_id='tt1234567',
            trailer_key='https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            poster_path='/full_poster.jpg',
            backdrop_path='/full_backdrop.png',
            homepage='https://fullmedia.example.com',
            tagline='Every field included',
            overview='Complete synopsis for the newly added movie.',
            genre_ids=['18'],
            actor_id=['10'],
            actor_name=[''],
            role=['Star'],
            director_id=[''],
            director_name=['Manual Director'],
        )
        self.assertEqual(created.status_code, 303)
        created_html = self.client.get(created.location).data
        self.assertIn(b'Full Media Film', created_html)
        self.assertIn(b'Every field included', created_html)
        self.assertIn(b'Complete synopsis for the newly added movie.', created_html)
        self.assertIn(b'https://www.youtube.com/watch?v=dQw4w9WgXcQ', created_html)
        self.assertIn(b'https://www.imdb.com/title/tt1234567/', created_html)
        self.assertIn(b'https://fullmedia.example.com', created_html)
        self.assertIn(b'/full_poster.jpg', created_html)

        with db.connection(self.path) as c:
            new_mid = c.execute("SELECT id FROM films WHERE title='Full Media Film'").fetchone()[0]
            media = dict(c.execute('SELECT * FROM film_media WHERE movie_id=?', (new_mid,)).fetchone())
            self.assertEqual(media['backdrop_path'], '/full_backdrop.png')
            self.assertEqual(media['trailer_key'], 'dQw4w9WgXcQ')
            self.assertEqual(media['runtime'], 118)

        # Invalid media fields are rejected cleanly.
        for bad in [
            dict(title='Bad Media', release_date='2024-02-30'),
            dict(title='Bad Media', imdb_id='12345'),
            dict(title='Bad Media', homepage='javascript:alert(1)'),
            dict(title='Bad Media', poster_path='invalid-path.txt'),
            dict(title='Bad Media', trailer_key='bad key!'),
            dict(title='Bad Media', runtime='-5'),
        ]:
            with self.subTest(bad=bad):
                self.assertEqual(self.manual_post(**bad).status_code, 400)

        # Edit an existing movie (Movie #1): update title, numbers, media (clearing tagline), genres, cast, directors.
        edited = self.manual_post(
            entry_mode='edit',
            movie_id='1',
            title='Edited First Movie',
            budget='15000000',
            revenue='45000000',
            vote_average='9.1',
            vote_count='350',
            release_date='1996-01-02',
            runtime='95',
            imdb_id='tt0114710',
            trailer_key='abcDEF12345',
            poster_path='/edited1.webp',
            backdrop_path='/edited_bg1.jpg',
            homepage='https://edited.example.com',
            tagline='',
            overview='Edited plot summary.',
            genre_ids=[],
            actor_id=['12'],
            actor_name=[''],
            role=['Replacement Lead'],
            director_id=[''],
            director_name=['Edited Director'],
        )
        self.assertEqual(edited.status_code, 303)
        self.assertEqual(edited.location, '/movie/1')
        edited_html = self.client.get('/movie/1').data
        self.assertIn(b'Edited First Movie', edited_html)
        self.assertIn(b'Edited plot summary.', edited_html)
        self.assertIn(b'Replacement Lead', edited_html)
        self.assertIn(b'Edited Director', edited_html)
        self.assertNotIn(b'To infinity', edited_html)
        self.assertNotIn(b'Hero', edited_html)
        with db.connection(self.path) as c:
            self.assertEqual(c.execute('SELECT title FROM films WHERE id=1').fetchone()[0], 'Edited First Movie')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM film_genres WHERE movie_id=1').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT actor_id FROM cast_roles WHERE movie_id=1').fetchone()[0], 12)
            self.assertIsNone(c.execute('SELECT tagline FROM film_media WHERE movie_id=1').fetchone()[0])
            self.assertFalse(c.execute('PRAGMA foreign_key_check').fetchall())
        # Combined search uses the edited manual values.
        search_html = self.client.get('/movie-search?title=Edited+First+Movie').data
        self.assertIn(b'$15,000,000', search_html)
        self.assertIn(b'9.1', search_html)

        # Delete requires exact confirmation phrase "Yes, I want to remove."
        for bad_phrase in ['', 'yes', 'Yes, I want to remove', 'Yes, I want to remove!']:
            resp = self.manual_post(action='delete', movie_id=str(new_mid), confirm_delete=bad_phrase)
            self.assertEqual(resp.status_code, 400)
            with db.connection(self.path) as c:
                self.assertTrue(c.execute('SELECT 1 FROM films WHERE id=?', (new_mid,)).fetchone())

        self.assertEqual(self.manual_post(action='delete', movie_id='999999', confirm_delete='Yes, I want to remove.').status_code, 400)

        with db.connection(self.path) as c:
            before_del = db.version(c)
        deleted = self.manual_post(action='delete', movie_id=str(new_mid), confirm_delete='Yes, I want to remove.')
        self.assertEqual(deleted.status_code, 303)
        self.assertEqual(deleted.location, '/manual-entry')
        self.assertIn(b'Removed &#34;Full Media Film&#34;', self.client.get('/manual-entry').data)
        with db.connection(self.path) as c:
            self.assertNotEqual(db.version(c), before_del)
            for tbl, col in [('films', 'id'), ('film_values', 'movie_id'), ('film_media', 'movie_id'),
                             ('film_genres', 'movie_id'), ('cast_roles', 'movie_id'), ('film_directors', 'movie_id')]:
                self.assertFalse(c.execute(f'SELECT 1 FROM {tbl} WHERE {col}=?', (new_mid,)).fetchone())
            self.assertFalse(c.execute('PRAGMA foreign_key_check').fetchall())

if __name__=='__main__':unittest.main()
