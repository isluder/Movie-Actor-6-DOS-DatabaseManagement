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
