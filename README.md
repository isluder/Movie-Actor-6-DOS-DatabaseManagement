# Film Reel-ational Data

Andrew and Isaac's Flask + SQLite Database Management project. Search movies,
compare values from two datasets, find similar movies, and explore actor–movie
connections through a six-degrees graph. Build a free-form knowledge graph in
your browser. No account is required.

## Run with Docker (default)

From the repository root, launch the app in a container (supports Docker and Podman):

```bash
./run-app.bash
```

Or using Compose:

```bash
docker compose up --build
```

Open <http://127.0.0.1:5001> (set `PORT=5002 ./run-app.bash` to use another port).
The container mounts the repository at `/app` so `src/movies.db`,
`src/movies.db.similarity.json.gz`, `config.yaml`, `.env`, and `CSV-Files/` persist
on the host.

Run one-off maintenance or test commands in the same container by passing them to
`./run-app.bash` (or `docker compose run --rm app ...`):

```bash
# Build or rebuild the SQLite catalog from CSV-Files/
./run-app.bash python src/ingest_data.py rebuild --dataset both --confirm

# Build the similarity index
./run-app.bash python -m flask --app src.app:create_app build-similarity-index

# Run Python unit tests
./run-app.bash python -m unittest discover -s tests -v
```

Rebuild once when upgrading an existing database. Each rebuild validates a staged
catalog, backs up the old database in `src/backups/`, and replaces the schema and
data in one transaction. Failed staging or activation leaves the previous catalog
intact. Restart the container after upgrading. Importing Python modules never builds
a catalog, and missing data never silently falls back to the demo.

## Run locally (without Docker)

```bash
python -m pip install -r requirements.txt
python src/ingest_data.py rebuild --dataset both --confirm
python -m flask --app src.app:create_app run --port 5001
```

## Schema

See [src/schema.sql](src/schema.sql) for definitions and constraints.

| Table | Purpose |
|---|---|
| `films` | Movie identity and display title |
| `people` | Actor and director identities and canonical names |
| `cast_roles` | Movie–actor links, characters, source, and credit order |
| `catalog_genres` | Genre identities and names |
| `film_genres` | Movie–genre links by source |
| `film_directors` | Movie–director links by source |
| `film_values` | Each source's title, budget, revenue, rating, and vote count |
| `film_media` | Display metadata and media links (overview, tagline, release date, runtime, IMDb ID, images, trailer) |
| `catalog_meta` | Current catalog version, schema version, and import summary |

`film_values` keeps the numerical fields outside `films` so each dataset's values
remain available. Exact duplicate values collapse; conflicting records within the
same source remain separate variants. Multiple character roles per actor/movie are
retained. Actor names use the first imported name for each TMDB ID. Movie search
and cast/genre filters browse the combined catalog; the numerical source selector
controls ratings and financial values. The graph has a separate source selector
for its cast network.

Manual Entry uses a signed form token; no account is required.

## Data sources and comparison

Canonical inputs:

```text
CSV-Files/
  TMDB 5000 Movie Dataset/
    tmdb_5000_movies.csv
    tmdb_5000_credits.csv
  The Movies Dataset/
    movies_metadata.csv
    credits.csv
  TMDB API Cache/
    tmdb_api_cache.csv
```

The importer (`src/ingest_data.py`) performs no network downloads; optional live
TMDB API syncing and enrichment use `flask sync-tmdb` (or Settings) with
`TMDB_READ_TOKEN` / `TMDB_API_KEY` in `.env`, caching results to
`CSV-Files/TMDB API Cache/tmdb_api_cache.csv`.

Numerical queries default to The Movies Dataset. All numerical filters and arithmetic
use the chosen source together. Missing records and ambiguous same-source variants
are excluded from numerical filtering and aggregates, with coverage counts shown.
Invalid/missing numbers become NULL; source zeros remain stored. Zero budget or
revenue means unknown for financial eligibility.

Hidden Gems defaults to rating ≥7.4, 50–4,500 votes, and known budget ≤$35M. Its
score is `rating * (1 + (1 - votes / (max_votes + 1)) * 0.25)`, a discovery heuristic.
Box-office shortfalls require known revenue below known production budget, with
a default minimum budget of $10M. Revenue minus production budget does not measure
studio profit. Sorting and summary statistics cover all matches before pagination.

## Graph and dashboards

Six Degrees finds shortest paths within six shared-film steps using the complete
selected cast network. Voice roles count; shared credits do not establish personal
contact. Rendering caps of 300 nodes and 1,000 edges do not limit path search.
Double-click graph nodes to expand neighbors in batches of 15. When enabled,
"Explore in Knowledge Graph Builder" opens the current visible graph, source
selection, and selected node in a new tab. Source labels and all roles remain
available on edges. Depth controls, textual paths, actor suggestions, and actor
distance statistics remain supported.

Dashboard cards can be customized and reset. Card preferences stay in browser
storage per page.

## Utility menu, SQL Search, and Manual Entry

The home page introduces the catalog and links to the enabled features. Movie
Search is at `/movie-search`; old root URLs with search parameters redirect there.
The top-right ≡ menu links to enabled pages (Home, Build your own knowledge graph,
Movie Search, Source Differences, SQL Search, Manual Entry, Settings) and the
Light/Dark mode button. Hidden Gems, Bombed at the Box Office, Six Degrees, and
Similar Movies are visible navigation tabs. Theme choice persists in browser storage.

SQL Search accepts a single read-only query, including joins and CTEs. Example
buttons load editable queries; they do not execute automatically. A table
reference lists the actual schema. Queries use a read-only SQLite connection
with an authorizer that rejects writes, schema changes, PRAGMAs, and database
attachments. Results show at most 500 rows, cell text is shortened to 2,000
characters, and queries have a two-second execution limit.

Manual Entry creates a movie with an allocated negative ID, or adds separate
manual-source values to an existing movie ID. Optional cast rows can reference
existing actor IDs or create distinct new actors; genres come from the catalog's
list. Blank numeric fields remain unknown. All fields validate before the entry
is committed in one transaction. Imported values stay intact. Catalog rebuilds
replace manual entries, with a pre-rebuild backup.

## Similar Movies and knowledge graph explorer

Similar Movies searches by title, then ranks the other movies by cosine similarity
over sparse TF–IDF vectors of actor IDs, director IDs, title words, and genre IDs.
No model download or extra Python dependency is required.

The full index is built only by an explicit command, never during page loads:

```bash
# Read-only timing estimate from up to 1,500 movies:
./run-app.bash python -m flask --app src.app:create_app build-similarity-index --benchmark
# Build the complete catalog index:
./run-app.bash python -m flask --app src.app:create_app build-similarity-index
```

The compressed index sits beside the database as `*.db.similarity.json.gz` and
is excluded from Git. Rebuild it after a catalog rebuild or Manual Entry: the page
refuses an index from an older catalog version.

## Configuration

Every application page has a switch under `application_features` in `config.yaml`:
Home Page, Movie Details, Setup Page, Movie Search, Hidden Gems, Bombed at the Box Office,
Source Differences, Six Degrees, Interactive Graph, Dashboard Statistics, SQL Previews,
SQL Search, Manual Entry, Similar Movies, Build your own knowledge graph, and Settings.

Set `Enable` or `Disable`, then restart the app. Disabled pages and their associated
APIs return 404, and their links are removed or hidden. Set `MOVIE_CONFIG_FILE` to
select another configuration file.

## Validate, rebuild, and recover

```bash
# Validate the complete input without changing the active database:
./run-app.bash python src/ingest_data.py validate --dataset both

# Rebuild and migrate, with a pre-rebuild backup:
./run-app.bash python src/ingest_data.py rebuild --dataset both --confirm

# Small isolated demo database:
./run-app.bash python src/ingest_data.py rebuild --dataset demo --db /tmp/movie-demo.db --confirm
```

Selections are `both`, `movies`, `tmdb`, and `demo`. `--data-dir` selects the parent
of the dataset directories; `--db` selects the output. `--max-cast N` explicitly
creates an incomplete catalog, labeled in the import summary.

## Tests

```bash
python -m unittest discover -s tests -v
node tests/test_graph_ui.cjs
node tests/test_dashboard_ui.cjs
node tests/test_distances_ui.cjs
node tests/test_knowledge_graph_ui.cjs
```
