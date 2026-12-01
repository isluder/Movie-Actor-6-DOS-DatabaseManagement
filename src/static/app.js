'use strict';
for (const input of document.querySelectorAll('[data-actor-target]')) {
  const wrapper = input.closest('.actor-picker');
  const options = wrapper.querySelector('.actor-options');
  const target = document.getElementById(input.dataset.actorTarget);
  let timer, controller, sequence = 0;
  input.addEventListener('input', () => {
    clearTimeout(timer); controller?.abort(); target.value = ''; options.replaceChildren();
    target.dispatchEvent(new Event('change', {bubbles:true}));
    const seq = ++sequence;
    if (input.value.trim().length < 2) return;
    timer = setTimeout(async () => {
      controller = new AbortController();
      try {
        const response = await fetch('/api/actors?' + new URLSearchParams({q: input.value}), {signal: controller.signal});
        if (!response.ok) return;
        const data = await response.json();
        if (seq !== sequence) return;
        for (const actor of data.actors) {
          const button = document.createElement('button'); button.type = 'button';
          button.textContent = `${actor.name} · ID ${actor.id} · ${actor.movie_count} movies`;
          button.addEventListener('click', () => {
            target.value = actor.id; input.value = actor.name; options.replaceChildren();
            target.dispatchEvent(new Event('change', {bubbles:true}));
            const hint = wrapper.querySelector('.hint'); if (hint) hint.textContent = `Selected ID: ${actor.id}`;
          }); options.append(button);
        }
      } catch (error) { if (error.name !== 'AbortError') options.textContent = 'Actor lookup unavailable. Try again.'; }
    }, 200);
  });
}

const siteMenu = document.getElementById('site-menu');
if (siteMenu) {
  document.addEventListener('click', event => {
    if (!siteMenu.contains(event.target)) siteMenu.open = false;
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && siteMenu.open) {
      siteMenu.open = false;
      siteMenu.querySelector('summary').focus();
    }
  });
}

document.addEventListener('toggle', event => {
  if (event.target.matches?.('details.info-tip') && event.target.open) {
    for (const tip of document.querySelectorAll('details.info-tip[open]')) {
      if (tip !== event.target) tip.open = false;
    }
  }
}, true);
document.addEventListener('click', event => {
  for (const tip of document.querySelectorAll('details.info-tip[open]')) {
    if (!tip.contains(event.target)) tip.open = false;
  }
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') {
    for (const tip of document.querySelectorAll('details.info-tip[open]')) tip.open = false;
  }
});
const castRows = document.getElementById('manual-cast-rows');
if (castRows) {
  document.getElementById('add-cast-row').addEventListener('click', () => {
    if (castRows.children.length >= 100) return;
    castRows.append(document.getElementById('manual-cast-template').content.cloneNode(true));
    castRows.lastElementChild.querySelector('input').focus();
  });
  castRows.addEventListener('click', event => {
    if (event.target.closest('[data-remove-cast]')) event.target.closest('.manual-cast-row').remove();
  });
}

const directorRows = document.getElementById('manual-director-rows');
if (directorRows) {
  document.getElementById('add-director-row').addEventListener('click', () => {
    if (directorRows.children.length >= 50) return;
    directorRows.append(document.getElementById('manual-director-template').content.cloneNode(true));
    directorRows.lastElementChild.querySelector('input').focus();
  });
  directorRows.addEventListener('click', event => {
    if (event.target.closest('[data-remove-director]')) event.target.closest('.manual-director-row').remove();
  });
}

const sqlExamples = document.getElementById('sql-examples');
if (sqlExamples) {
  const examples = JSON.parse(sqlExamples.textContent);
  const editor = document.getElementById('sql');
  for (const button of document.querySelectorAll('[data-sql-example]')) {
    button.addEventListener('click', () => {
      const example = examples[Number(button.dataset.sqlExample)];
      editor.value = example.sql;
      editor.focus();
      editor.setSelectionRange(0, 0);
      document.getElementById('sql-example-status').textContent = `Loaded ${example.label}. Edit the query, then choose Run query.`;
    });
  }
}

for (const input of document.querySelectorAll('[data-movie-autocomplete]')) {
  const list = document.getElementById(input.dataset.movieAutocomplete);
  const picker = input.closest('.movie-picker');
  const status = document.getElementById('similar-autocomplete-status');
  let timer, controller, sequence = 0, activeIndex = -1, items = [];

  const closeList = () => {
    list.replaceChildren();
    list.hidden = true;
    activeIndex = -1;
    items = [];
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  };

  const selectMovie = movie => {
    const params = new URLSearchParams({movie_id: String(movie.id), q: movie.title});
    for (const inputWeight of document.querySelectorAll('[data-sync-weight]')) {
      params.set(`w_${inputWeight.dataset.syncWeight}`, inputWeight.value);
    }
    window.location.assign('/similar-movies?' + params.toString());
  };

  const setActive = nextIndex => {
    const buttons = list.querySelectorAll('[role="option"]');
    if (!buttons.length) return;
    activeIndex = (nextIndex + buttons.length) % buttons.length;
    buttons.forEach((button, index) => {
      const active = index === activeIndex;
      button.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) {
        input.setAttribute('aria-activedescendant', button.id);
        button.scrollIntoView({block: 'nearest'});
      }
    });
  };

  input.addEventListener('input', () => {
    clearTimeout(timer);
    controller?.abort();
    const seq = ++sequence;
    const value = input.value.trim();
    if (value.length < 2) {
      closeList();
      if (status) status.textContent = '';
      return;
    }
    timer = setTimeout(async () => {
      controller = new AbortController();
      try {
        const response = await fetch('/api/similar-movies/suggestions?' + new URLSearchParams({q: value}), {signal: controller.signal});
        if (!response.ok) return;
        const data = await response.json();
        if (seq !== sequence) return;
        items = data.movies || [];
        list.replaceChildren();
        activeIndex = -1;
        input.removeAttribute('aria-activedescendant');
        if (!items.length) {
          closeList();
          if (status) status.textContent = 'No instant title matches. Press Enter to search the full catalog.';
          return;
        }
        items.forEach((movie, index) => {
          const option = document.createElement('button');
          option.type = 'button';
          option.className = 'autocomplete-option';
          option.id = `${list.id}-option-${index}`;
          option.setAttribute('role', 'option');
          option.setAttribute('aria-selected', 'false');

          const main = document.createElement('span');
          main.className = 'autocomplete-option-main';
          const title = document.createElement('span');
          title.className = 'autocomplete-option-title';
          title.textContent = movie.title;
          main.append(title);
          if (movie.genres && movie.genres.length) {
            const genres = document.createElement('span');
            genres.className = 'autocomplete-option-genres';
            genres.textContent = movie.genres.join(' · ');
            main.append(genres);
          }

          const meta = document.createElement('span');
          meta.className = 'autocomplete-option-id';
          meta.textContent = `Movie #${movie.id}`;

          option.append(main, meta);
          option.addEventListener('mousedown', event => event.preventDefault());
          option.addEventListener('click', () => selectMovie(movie));
          list.append(option);
        });
        list.hidden = false;
        input.setAttribute('aria-expanded', 'true');
        if (status) status.textContent = `${items.length} matching titles — click one or use ↑/↓ and Enter.`;
      } catch (error) {
        if (error.name !== 'AbortError' && status) {
          closeList();
          status.textContent = 'Autocomplete unavailable. Press Enter to search normally.';
        }
      }
    }, 180);
  });

  input.addEventListener('keydown', event => {
    if (list.hidden || !items.length) return;
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActive(activeIndex + 1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActive(activeIndex <= 0 ? items.length - 1 : activeIndex - 1);
    } else if (event.key === 'Enter' && activeIndex >= 0 && items[activeIndex]) {
      event.preventDefault();
      selectMovie(items[activeIndex]);
    } else if (event.key === 'Escape') {
      closeList();
    }
  });

  document.addEventListener('click', event => {
    if (picker && !picker.contains(event.target)) closeList();
  });
}

for (const form of document.querySelectorAll('[data-busy-form]')) {
  form.addEventListener('submit', () => {
    const button = form.querySelector('button[type="submit"]');
    const status = form.querySelector('.settings-busy-status');
    if (button) {
      button.disabled = true;
      if (button.dataset.busyLabel) button.textContent = button.dataset.busyLabel;
    }
    if (status) status.textContent = 'Working — please wait until this completes…';
  });
}

for (const img of document.querySelectorAll('[data-poster-img]')) {
  img.addEventListener('error', () => {
    img.hidden = true;
    const fallback = img.nextElementSibling;
    if (fallback) fallback.hidden = false;
  });
}

const discoverBox = document.getElementById('tmdb-discover-box');
if (discoverBox) {
  const progress = document.getElementById('tmdb-discover-progress');
  const message = document.getElementById('tmdb-discover-message');
  const percent = document.getElementById('tmdb-discover-percent');
  const counts = document.getElementById('tmdb-discover-counts');
  const pill = document.getElementById('tmdb-discover-pill');
  const startBtn = document.getElementById('tmdb-discover-start');
  const cancelForm = document.getElementById('tmdb-discover-cancel-form');

  const renderStatus = data => {
    if (!data || data.state === 'idle') return;
    discoverBox.hidden = false;
    discoverBox.dataset.syncState = data.state;
    const pct = Number(data.percent || 0);
    if (progress) progress.value = pct;
    if (percent) percent.textContent = `${pct.toFixed(1)}%`;
    if (message) message.textContent = data.message || '';
    if (counts) {
      const skipped = data.skipped_cached ? `, ${data.skipped_cached.toLocaleString()} cached` : '';
      const failed = data.failed ? `, ${data.failed.toLocaleString()} failed` : '';
      counts.textContent = `Discovered ${(data.discovered || 0).toLocaleString()} · Imported ${(data.completed || 0).toLocaleString()} / ${(data.total || 0).toLocaleString()} (${(data.new_movies || 0).toLocaleString()} new, ${(data.updated_movies || 0).toLocaleString()} updated${skipped}${failed}) · ${data.elapsed_seconds || 0}s`;
    }
    if (pill) {
      pill.textContent = data.state.charAt(0).toUpperCase() + data.state.slice(1);
      pill.className = 'status-pill ' + (data.state === 'running' ? 'status-warn' : data.state === 'completed' ? 'status-ready' : 'status-missing');
    }
    const running = data.state === 'running';
    if (startBtn) startBtn.disabled = running;
    if (cancelForm) cancelForm.hidden = !running;
  };

    if (discoverBox.dataset.syncState === 'running') {
    const timer = setInterval(async () => {
      try {
        const response = await fetch('/api/settings/tmdb-sync-status');
        if (!response.ok) return;
        const data = await response.json();
        renderStatus(data);
        if (data.state !== 'running') clearInterval(timer);
      } catch {
        // Keep polling on transient network hiccups while Flask is busy.
      }
    }, 1200);
  }
}

const similarWorkbench = document.getElementById('similar-workbench');
if (similarWorkbench) {
  const form = document.getElementById('similar-weights-form');
  const grid = document.getElementById('similar-results-grid');
  const countPill = document.getElementById('similar-count-pill');
  const methodology = document.getElementById('similar-methodology');
  const status = document.getElementById('similar-weights-status');
  const movieId = similarWorkbench.dataset.movieId;
  const movieDetailsEnabled = similarWorkbench.dataset.movieDetails !== 'disabled';
  const sliders = [...form.querySelectorAll('[data-weight-slider]')];
  const PRESETS = {
    recommended: {genre: 4, actor: 3, director: 3, title: 1},
    equal: {genre: 1, actor: 1, director: 1, title: 1},
  };
  let timer, controller, sequence = 0;

  const currentWeights = () => {
    const out = {};
    for (const slider of sliders) out[slider.dataset.weightSlider] = Number(slider.value);
    return out;
  };

  const updateReadouts = () => {
    const weights = currentWeights();
    let total = 0;
    for (const slider of sliders) {
      const key = slider.dataset.weightSlider;
      const shareNode = form.querySelector(`[data-weight-share="${key}"]`);
      if (shareNode && shareNode.textContent !== 'n/a') total += weights[key];
    }
    for (const slider of sliders) {
      const key = slider.dataset.weightSlider;
      const val = weights[key];
      const output = document.getElementById(`w-${key}-value`);
      if (output) output.textContent = String(val);
      const shareNode = form.querySelector(`[data-weight-share="${key}"]`);
      if (shareNode && shareNode.textContent !== 'n/a') {
        const pct = total > 0 ? Math.round((val / total) * 100) : 0;
        shareNode.textContent = `${pct}%`;
      }
      const synced = document.querySelector(`[data-sync-weight="${key}"]`);
      if (synced) synced.value = String(val);
    }
    if (methodology) {
      methodology.textContent = `Weights: genres ${weights.genre} · cast ${weights.actor} · directors ${weights.director} · title ${weights.title}.`;
    }
  };

  const renderResults = (results, weights) => {
    grid.replaceChildren();
    if (countPill) countPill.textContent = `${results.length} similar films`;
    if (!results.length) {
      const empty = document.createElement('p');
      empty.className = 'empty-results';
      empty.textContent = 'No movies share these active features in the catalog.';
      grid.append(empty);
      return;
    }
    const weightParams = new URLSearchParams({
      w_genre: String(weights.genre),
      w_actor: String(weights.actor),
      w_director: String(weights.director),
      w_title: String(weights.title),
    });
    for (const movie of results) {
      const card = document.createElement('article');
      card.className = 'panel similar-card';

      const top = document.createElement('div');
      top.className = 'similar-card-top';
      const badge = document.createElement('span');
      badge.className = 'rating-badge';
      badge.textContent = `${(movie.score * 100).toFixed(1)}% match`;
      const idLabel = document.createElement('small');
      idLabel.textContent = `Movie #${movie.id}`;
      top.append(badge, idLabel);

      const h3 = document.createElement('h3');
      if (movieDetailsEnabled) {
        const link = document.createElement('a');
        link.href = `/movie/${movie.id}`;
        link.textContent = movie.title;
        h3.append(link);
      } else {
        const span = document.createElement('span');
        span.textContent = movie.title;
        h3.append(span);
      }

      const reasons = document.createElement('p');
      reasons.className = 'similar-reasons';
      const strong = document.createElement('strong');
      strong.textContent = 'Shared: ';
      const shown = (movie.reasons || []).slice(0, 12);
      reasons.append(strong, shown.join(' · ') + ((movie.reasons || []).length > 12 ? ' …' : ''));

      const pivot = document.createElement('a');
      pivot.className = 'similar-pivot';
      const pivotParams = new URLSearchParams(weightParams);
      pivotParams.set('movie_id', String(movie.id));
      pivot.href = '/similar-movies?' + pivotParams.toString();
      pivot.textContent = 'Find movies like this →';

      card.append(top, h3, reasons, pivot);
      grid.append(card);
    }
  };

  const refreshRecommendations = async () => {
    clearTimeout(timer);
    controller?.abort();
    const seq = ++sequence;
    const weights = currentWeights();
    const params = new URLSearchParams(new FormData(form));
    history.replaceState(null, '', '/similar-movies?' + params.toString());
    controller = new AbortController();
    if (status) status.textContent = 'Updating matches…';
    try {
      const response = await fetch('/api/similar-movies/recommend?' + params.toString(), {signal: controller.signal});
      const data = await response.json();
      if (seq !== sequence) return;
      if (!response.ok) {
        if (status) status.textContent = Object.values(data.errors || {}).join(' ') || 'Could not update recommendations.';
        return;
      }
      renderResults(data.results || [], weights);
      if (status) status.textContent = '';
    } catch (error) {
      if (seq === sequence && error.name !== 'AbortError' && status) {
        status.textContent = 'Update failed. Choose Apply weights to retry.';
      }
    }
  };

  for (const slider of sliders) {
    slider.addEventListener('input', () => {
      updateReadouts();
      clearTimeout(timer);
      timer = setTimeout(refreshRecommendations, 120);
    });
  }

  for (const button of form.querySelectorAll('[data-weight-preset]')) {
    button.addEventListener('click', () => {
      const preset = PRESETS[button.dataset.weightPreset];
      if (!preset) return;
      for (const slider of sliders) {
        const key = slider.dataset.weightSlider;
        if (key in preset) slider.value = String(preset[key]);
      }
      updateReadouts();
      refreshRecommendations();
    });
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    updateReadouts();
    refreshRecommendations();
  });

  updateReadouts();
}

const manualForm = document.getElementById('manual-entry-form');
if (manualForm) {
  const movieIdInput = document.getElementById('movie_id');
  const titleInput = document.getElementById('title');
  const entryModeInput = document.getElementById('entry_mode');
  const loadIdButton = document.getElementById('manual-load-id');
  const resetButton = document.getElementById('manual-reset-entry');
  const editBanner = document.getElementById('manual-edit-banner');
  const editBannerText = document.getElementById('manual-edit-banner-text');
  const lookupStatus = document.getElementById('manual-lookup-status');
  const saveButton = document.getElementById('manual-save-btn');
  const suggestionsList = document.getElementById('manual-movie-suggestions');
  const deleteMovieIdInput = document.getElementById('delete_movie_id');
  const deleteTrigger = document.getElementById('manual-delete-trigger');
  const deleteHint = document.getElementById('manual-delete-hint');
  const deleteConfirmBox = document.getElementById('manual-delete-confirm-box');
  const deleteTargetLabel = document.getElementById('manual-delete-target-label');
  const confirmDeleteInput = document.getElementById('confirm_delete');
  const confirmDeleteBtn = document.getElementById('manual-delete-confirm');
  const cancelDeleteBtn = document.getElementById('manual-delete-cancel');

  const CONFIRM_PHRASE = 'Yes, I want to remove.';
  const SCALAR_FIELDS = ['budget', 'revenue', 'vote_average', 'vote_count'];
  const MEDIA_FIELDS = ['overview', 'tagline', 'release_date', 'runtime', 'imdb_id', 'poster_path', 'backdrop_path', 'homepage', 'trailer_key'];

  let formDirty = false;
  let idTimer, idController;
  let acTimer, acController, acSequence = 0, acActiveIndex = -1, acItems = [];

  const syncDeleteState = (titleLabel = '') => {
    const rawId = (movieIdInput?.value || '').trim();
    const isValidId = /^-?\d+$/.test(rawId);
    if (deleteMovieIdInput) deleteMovieIdInput.value = rawId;
    if (deleteTrigger) deleteTrigger.disabled = !isValidId;
    if (deleteHint) {
      deleteHint.textContent = isValidId
        ? `Ready to remove Movie #${rawId}.`
        : 'Enter or load a movie ID above first.';
    }
    if (deleteTargetLabel) {
      if (isValidId && titleLabel) {
        deleteTargetLabel.textContent = `${titleLabel} (Movie #${rawId})`;
      } else if (isValidId) {
        deleteTargetLabel.textContent = `Movie #${rawId}`;
      } else {
        deleteTargetLabel.textContent = 'this movie';
      }
    }
    if (!isValidId && deleteConfirmBox) {
      deleteConfirmBox.hidden = true;
    }
  };

  const syncConfirmButton = () => {
    if (!confirmDeleteBtn || !confirmDeleteInput) return;
    confirmDeleteBtn.disabled = confirmDeleteInput.value.trim() !== CONFIRM_PHRASE;
  };

  const closeSuggestions = () => {
    if (!suggestionsList) return;
    suggestionsList.replaceChildren();
    suggestionsList.hidden = true;
    acActiveIndex = -1;
    acItems = [];
    titleInput?.setAttribute('aria-expanded', 'false');
    titleInput?.removeAttribute('aria-activedescendant');
  };

  const setCastRows = rows => {
    const container = document.getElementById('manual-cast-rows');
    const template = document.getElementById('manual-cast-template');
    if (!container || !template) return;
    container.replaceChildren();
    const list = rows && rows.length ? rows : [{actor_id: '', actor_name: '', role: ''}];
    for (const item of list) {
      const fragment = template.content.cloneNode(true);
      const row = fragment.querySelector('.manual-cast-row');
      row.querySelector('[name="actor_id"]').value = item.actor_id != null && item.actor_id !== '' ? String(item.actor_id) : '';
      row.querySelector('[name="actor_name"]').value = '';
      row.querySelector('[name="role"]').value = item.role || '';
      const label = row.querySelector('[data-person-name]');
      if (label) {
        if (item.actor_name) {
          label.textContent = `Loaded: ${item.actor_name}`;
          label.hidden = false;
        } else {
          label.textContent = '';
          label.hidden = true;
        }
      }
      container.append(fragment);
    }
  };

  const setDirectorRows = rows => {
    const container = document.getElementById('manual-director-rows');
    const template = document.getElementById('manual-director-template');
    if (!container || !template) return;
    container.replaceChildren();
    const list = rows && rows.length ? rows : [{director_id: '', director_name: ''}];
    for (const item of list) {
      const fragment = template.content.cloneNode(true);
      const row = fragment.querySelector('.manual-director-row');
      row.querySelector('[name="director_id"]').value = item.director_id != null && item.director_id !== '' ? String(item.director_id) : '';
      row.querySelector('[name="director_name"]').value = '';
      const label = row.querySelector('[data-person-name]');
      if (label) {
        if (item.director_name) {
          label.textContent = `Loaded: ${item.director_name}`;
          label.hidden = false;
        } else {
          label.textContent = '';
          label.hidden = true;
        }
      }
      container.append(fragment);
    }
  };

  const populateMovie = movie => {
    entryModeInput.value = 'edit';
    movieIdInput.value = String(movie.id);
    titleInput.value = movie.title || '';
    for (const key of SCALAR_FIELDS) {
      const el = document.getElementById(key);
      if (el) el.value = movie[key] != null ? String(movie[key]) : '';
    }
    const media = movie.media || {};
    for (const key of MEDIA_FIELDS) {
      const el = document.getElementById(key);
      if (el) el.value = media[key] != null ? String(media[key]) : '';
    }
    const selectedGenres = new Set((movie.genre_ids || []).map(String));
    for (const cb of manualForm.querySelectorAll('input[name="genre_ids"]')) {
      cb.checked = selectedGenres.has(cb.value);
    }
    setCastRows(movie.cast || []);
    setDirectorRows(movie.directors || []);

    if (editBanner) editBanner.hidden = false;
    if (editBannerText) {
      const src = movie.sources && movie.sources.length ? ` (Sources: ${movie.sources.join(', ')})` : '';
      editBannerText.textContent = `Movie #${movie.id} · ${movie.title}${src}`;
    }
    if (saveButton) saveButton.textContent = 'Save changes';
    if (lookupStatus) lookupStatus.textContent = `Populated all fields for Movie #${movie.id} (${movie.title}). Edit any fields and click Save changes.`;
    formDirty = false;
    closeSuggestions();
    syncDeleteState(movie.title || '');
  };

  const resetToNewEntry = () => {
    entryModeInput.value = 'create';
    movieIdInput.value = '';
    titleInput.value = '';
    for (const key of [...SCALAR_FIELDS, ...MEDIA_FIELDS]) {
      const el = document.getElementById(key);
      if (el) el.value = '';
    }
    for (const cb of manualForm.querySelectorAll('input[name="genre_ids"]')) {
      cb.checked = false;
    }
    setCastRows([]);
    setDirectorRows([]);
    if (editBanner) editBanner.hidden = true;
    if (editBannerText) editBannerText.textContent = '';
    if (saveButton) saveButton.textContent = 'Save entry';
    if (lookupStatus) lookupStatus.textContent = '';
    formDirty = false;
    closeSuggestions();
    syncDeleteState('');
  };

  const fetchAndPopulateById = async (rawId, {onlyIfEmpty = false} = {}) => {
    const trimmed = String(rawId || '').trim();
    if (!/^-?\d+$/.test(trimmed)) {
      if (!onlyIfEmpty && lookupStatus) {
        lookupStatus.textContent = 'Enter a valid numeric movie ID to load.';
      }
      return;
    }
    idController?.abort();
    idController = new AbortController();
    try {
      const response = await fetch('/api/manual-entry/movie?' + new URLSearchParams({movie_id: trimmed}), {signal: idController.signal});
      const data = await response.json();
      if (!response.ok) {
        if (!onlyIfEmpty && lookupStatus) {
          lookupStatus.textContent = Object.values(data.errors || {}).join(' ') || `Movie #${trimmed} was not found.`;
        }
        return;
      }
      if (onlyIfEmpty && formDirty) {
        if (lookupStatus) {
          lookupStatus.textContent = `Found Movie #${data.movie.id} (${data.movie.title}). Click Load to populate its fields.`;
        }
        return;
      }
      populateMovie(data.movie);
    } catch (error) {
      if (error.name !== 'AbortError' && !onlyIfEmpty && lookupStatus) {
        lookupStatus.textContent = 'Could not load movie details. Try again.';
      }
    }
  };

  manualForm.addEventListener('input', event => {
    if (event.target !== movieIdInput) formDirty = true;
  });
  manualForm.addEventListener('change', event => {
    if (event.target !== movieIdInput) formDirty = true;
  });

  if (movieIdInput) {
    movieIdInput.addEventListener('input', () => {
      syncDeleteState('');
      clearTimeout(idTimer);
      const val = movieIdInput.value.trim();
      if (!val) {
        if (entryModeInput.value === 'edit') {
          entryModeInput.value = 'create';
          if (editBanner) editBanner.hidden = true;
          if (saveButton) saveButton.textContent = 'Save entry';
        }
        return;
      }
      if (/^-?\d+$/.test(val)) {
        idTimer = setTimeout(() => fetchAndPopulateById(val, {onlyIfEmpty: true}), 300);
      }
    });
    movieIdInput.addEventListener('keydown', event => {
      if (event.key === 'Enter') {
        event.preventDefault();
        clearTimeout(idTimer);
        fetchAndPopulateById(movieIdInput.value, {onlyIfEmpty: false});
      }
    });
  }

  loadIdButton?.addEventListener('click', () => {
    clearTimeout(idTimer);
    fetchAndPopulateById(movieIdInput?.value, {onlyIfEmpty: false});
  });

  resetButton?.addEventListener('click', resetToNewEntry);

  if (titleInput && suggestionsList) {
    const picker = titleInput.closest('.movie-picker');
    const setActiveOption = nextIndex => {
      const buttons = suggestionsList.querySelectorAll('[role="option"]');
      if (!buttons.length) return;
      acActiveIndex = (nextIndex + buttons.length) % buttons.length;
      buttons.forEach((button, index) => {
        const active = index === acActiveIndex;
        button.setAttribute('aria-selected', active ? 'true' : 'false');
        if (active) {
          titleInput.setAttribute('aria-activedescendant', button.id);
          button.scrollIntoView({block: 'nearest'});
        }
      });
    };

    titleInput.addEventListener('input', () => {
      clearTimeout(acTimer);
      acController?.abort();
      const seq = ++acSequence;
      const value = titleInput.value.trim();
      if (value.length < 2) {
        closeSuggestions();
        return;
      }
      acTimer = setTimeout(async () => {
        acController = new AbortController();
        try {
          const response = await fetch('/api/manual-entry/suggestions?' + new URLSearchParams({q: value}), {signal: acController.signal});
          if (!response.ok) return;
          const data = await response.json();
          if (seq !== acSequence) return;
          acItems = data.movies || [];
          suggestionsList.replaceChildren();
          acActiveIndex = -1;
          titleInput.removeAttribute('aria-activedescendant');
          if (!acItems.length) {
            closeSuggestions();
            return;
          }
          acItems.forEach((movie, index) => {
            const option = document.createElement('button');
            option.type = 'button';
            option.className = 'autocomplete-option';
            option.id = `${suggestionsList.id}-option-${index}`;
            option.setAttribute('role', 'option');
            option.setAttribute('aria-selected', 'false');

            const main = document.createElement('span');
            main.className = 'autocomplete-option-main';
            const titleEl = document.createElement('span');
            titleEl.className = 'autocomplete-option-title';
            titleEl.textContent = movie.title;
            main.append(titleEl);
            const subParts = [];
            if (movie.release_date) subParts.push(movie.release_date.slice(0, 4));
            if (movie.genres && movie.genres.length) subParts.push(movie.genres.join(' · '));
            if (subParts.length) {
              const metaSub = document.createElement('span');
              metaSub.className = 'autocomplete-option-genres';
              metaSub.textContent = subParts.join(' · ');
              main.append(metaSub);
            }
            const idEl = document.createElement('span');
            idEl.className = 'autocomplete-option-id';
            idEl.textContent = `Movie #${movie.id}`;

            option.append(main, idEl);
            option.addEventListener('mousedown', event => event.preventDefault());
            option.addEventListener('click', () => fetchAndPopulateById(movie.id, {onlyIfEmpty: false}));
            suggestionsList.append(option);
          });
          suggestionsList.hidden = false;
          titleInput.setAttribute('aria-expanded', 'true');
        } catch (error) {
          if (error.name !== 'AbortError') closeSuggestions();
        }
      }, 180);
    });

    titleInput.addEventListener('keydown', event => {
      if (suggestionsList.hidden || !acItems.length) return;
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        setActiveOption(acActiveIndex + 1);
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        setActiveOption(acActiveIndex <= 0 ? acItems.length - 1 : acActiveIndex - 1);
      } else if (event.key === 'Enter' && acActiveIndex >= 0 && acItems[acActiveIndex]) {
        event.preventDefault();
        fetchAndPopulateById(acItems[acActiveIndex].id, {onlyIfEmpty: false});
      } else if (event.key === 'Escape') {
        closeSuggestions();
      }
    });

    document.addEventListener('click', event => {
      if (picker && !picker.contains(event.target)) closeSuggestions();
    });
  }

  if (deleteTrigger && deleteConfirmBox) {
    deleteTrigger.addEventListener('click', () => {
      syncDeleteState(titleInput?.value.trim() || '');
      deleteConfirmBox.hidden = false;
      syncConfirmButton();
      confirmDeleteInput?.focus();
    });
  }
  cancelDeleteBtn?.addEventListener('click', () => {
    if (deleteConfirmBox) deleteConfirmBox.hidden = true;
    if (confirmDeleteInput) confirmDeleteInput.value = '';
    syncConfirmButton();
  });
  confirmDeleteInput?.addEventListener('input', syncConfirmButton);
  syncConfirmButton();
  syncDeleteState(titleInput?.value.trim() || '');
}
