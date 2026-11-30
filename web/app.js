(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const state = {
    overview: null,
    map: null,
    mapLoaded: false,
    loadedCogFlightId: null,
    padMarkers: [],
    cellsGeojson: null,
    paddocksGeojson: null,
    dungGeojson: null,
    animals: [],
    selectedEid: null,
    selectedFlightId: null,
    selectedDate: null,
    toastTimer: null,
    charts: {},
  };

  function showToast(msg, isError = false) {
    const el = $('toast');
    if (!el) return;
    el.textContent = msg;
    el.className = `toast show${isError ? ' err' : ''}`;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => { el.className = 'toast'; }, 3600);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    if (!res.ok) {
      const txt = await res.text();
      throw new Error(`${res.status}: ${txt}`);
    }
    return res.json();
  }

  function setBadge(id, label, ok) {
    const el = $(id);
    el.textContent = `${label}: ${ok ? 'OK' : 'DOWN'}`;
    el.className = `badge ${ok ? 'ok' : 'bad'}`;
  }

  async function refreshHealth() {
    try {
      const h = await api('/health');
      setBadge('hPostgis', 'PostGIS', h.postgis);
      setBadge('hTimescale', 'TimescaleDB', h.timescaledb);
      setBadge('hMinio', 'MinIO S3', h.minio);
      setBadge('hTitiler', 'TiTiler COG', h.titiler);
    } catch {
      ['hPostgis', 'hTimescale', 'hMinio', 'hTitiler'].forEach((id) => setBadge(id, id.slice(1), false));
    }
  }

  function getSelectedFlight() {
    if (!state.overview || !state.overview.flights.length) return null;
    return state.overview.flights.find((f) => f.flight_id === state.selectedFlightId) || state.overview.flights[0];
  }

  function initMap(bbox) {
    if (state.map) return;
    const center = bbox ? [(bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2] : [24.102, 56.951];
    state.map = new maplibregl.Map({
      container: 'map',
      style: {
        version: 8,
        sources: {
          osm: {
            type: 'raster',
            tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'],
            tileSize: 256,
            attribution: '&copy; OpenStreetMap contributors',
          },
        },
        layers: [{ id: 'osm-base', type: 'raster', source: 'osm' }],
      },
      center,
      zoom: 16,
      maxZoom: 21,
    });
    state.map.addControl(new maplibregl.NavigationControl(), 'top-right');
    state.map.on('error', (e) => {
      if (e && e.error && !String(e.error.message || '').includes('AbortError')) {
        console.warn('MapLibre warning:', e.error);
      }
    });

    state.map.on('load', () => {
      state.mapLoaded = true;
      updateMapSources();
      if (bbox) {
        state.map.fitBounds([[bbox[0], bbox[1]], [bbox[2], bbox[3]]], { padding: 30, duration: 0 });
      }
    });

    state.map.on('click', 'cells-fill', (e) => {
      if (!e.features || !e.features.length) return;
      const p = e.features[0].properties;
      const html = `
        <div style="min-width:225px">
          <b>${p.cell_id}</b> (${p.paddock_id || '—'} · ${p.zone_type})
          <table class="popup-table">
            <tr><td>Grass median / p10</td><td class="mono">${p.h_med_cm} / ${p.h_p10_cm} cm</td></tr>
            <tr><td>Share &lt; 5 cm</td><td class="mono">${(p.share_below5cm * 100).toFixed(0)}%</td></tr>
            <tr><td>NDVI / Dung</td><td class="mono">${p.ndvi} / ${p.dung_per_100m2} per 100m²</td></tr>
            <tr><td>Sheep-days (60d)</td><td class="mono">${p.sheep_days_60d}</td></tr>
            <tr><td>Rest / GDD7-28</td><td class="mono">${p.days_since_grazed} d / ${p.gdd_7_28}</td></tr>
            <tr><td>Factors Fh/Fw/Fk</td><td class="mono">${p.f_h} / ${p.f_w} / ${p.f_k}</td></tr>
            <tr><td>Factors Fm/Fz/Fr</td><td class="mono">${p.f_m} / ${p.f_z} / ${p.f_r}</td></tr>
            <tr><td><b>Risk Today / +7d</b></td><td class="mono"><b>${p.risk_score} (${p.risk_class}) / ${p.risk_7d_score}</b></td></tr>
          </table>
        </div>
      `;
      new maplibregl.Popup().setLngLat(e.lngLat).setHTML(html).addTo(state.map);
    });

    state.map.on('mouseenter', 'cells-fill', () => { state.map.getCanvas().style.cursor = 'pointer'; });
    state.map.on('mouseleave', 'cells-fill', () => { state.map.getCanvas().style.cursor = ''; });
  }

  function firstVectorLayerId(map) {
    for (const id of ['cells-fill', 'zones-fill', 'pads-line', 'dung-pts']) {
      if (map.getLayer(id)) return id;
    }
    return undefined;
  }

  function ensureCogLayers(map, fl, titiler) {
    if (!fl || state.loadedCogFlightId === fl.flight_id) return;

    ['cog-ortho-layer', 'cog-chm-layer'].forEach((lid) => { if (map.getLayer(lid)) map.removeLayer(lid); });
    ['cog-ortho-src', 'cog-chm-src'].forEach((sid) => { if (map.getSource(sid)) map.removeSource(sid); });

    const beforeId = firstVectorLayerId(map);

    if (fl.ortho_uri) {
      map.addSource('cog-ortho-src', {
        type: 'raster',
        tiles: [`${titiler}/cog/tiles/WebMercatorQuad/{z}/{x}/{y}.png?url=${encodeURIComponent(fl.ortho_uri)}`],
        tileSize: 256,
        bounds: fl.bbox || undefined,
        minzoom: 12,
        maxzoom: 21,
      });
      map.addLayer({
        id: 'cog-ortho-layer',
        type: 'raster',
        source: 'cog-ortho-src',
        layout: { visibility: $('lyOrtho').checked ? 'visible' : 'none' },
      }, beforeId);
    }

    if (fl.chm_uri) {
      map.addSource('cog-chm-src', {
        type: 'raster',
        tiles: [`${titiler}/cog/tiles/WebMercatorQuad/{z}/{x}/{y}.png?url=${encodeURIComponent(fl.chm_uri)}&rescale=0,20&colormap_name=ylgn`],
        tileSize: 256,
        bounds: fl.bbox || undefined,
        minzoom: 12,
        maxzoom: 21,
      });
      map.addLayer({
        id: 'cog-chm-layer',
        type: 'raster',
        source: 'cog-chm-src',
        paint: { 'raster-opacity': 0.85 },
        layout: { visibility: $('lyChm').checked ? 'visible' : 'none' },
      }, beforeId);
    }

    state.loadedCogFlightId = fl.flight_id;
  }

  function applyLayerVisibility() {
    if (!state.mapLoaded) return;
    const map = state.map;

    if (map.getLayer('cog-ortho-layer')) {
      map.setLayoutProperty('cog-ortho-layer', 'visibility', $('lyOrtho').checked ? 'visible' : 'none');
    }
    if (map.getLayer('cog-chm-layer')) {
      map.setLayoutProperty('cog-chm-layer', 'visibility', $('lyChm').checked ? 'visible' : 'none');
    }

    if (map.getLayer('cells-fill')) {
      const showToday = $('lyRisk').checked;
      const showForecast = $('lyForecast').checked;
      const riskProp = showForecast ? 'risk_7d_score' : 'risk_score';
      map.setPaintProperty('cells-fill', 'fill-color', [
        'interpolate', ['linear'], ['get', riskProp],
        0.0, '#2f8a4c', 0.35, '#d99b26', 0.65, '#c43b2d', 1.0, '#7d150e',
      ]);
      map.setLayoutProperty('cells-fill', 'visibility', (showToday || showForecast) ? 'visible' : 'none');
    }

    const padVis = $('lyPaddocks').checked ? 'visible' : 'none';
    ['zones-fill', 'pads-line'].forEach((id) => {
      if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', padVis);
    });
    state.padMarkers.forEach((mk) => {
      mk.getElement().style.display = padVis === 'visible' ? 'block' : 'none';
    });

    if (map.getLayer('dung-pts')) {
      map.setLayoutProperty('dung-pts', 'visibility', $('lyDung').checked ? 'visible' : 'none');
    }
  }

  function updateMapSources() {
    if (!state.mapLoaded) return;
    const map = state.map;
    const fl = getSelectedFlight();
    const titiler = state.overview.titiler_public_url;

    // 1. TiTiler COG layers (only reloaded if flight changes, always placed below vector layers)
    ensureCogLayers(map, fl, titiler);

    // 2. 10x10m Risk Grid
    if (state.cellsGeojson) {
      if (map.getSource('cells-src')) {
        map.getSource('cells-src').setData(state.cellsGeojson);
      } else {
        const beforePads = map.getLayer('zones-fill') ? 'zones-fill' : undefined;
        map.addSource('cells-src', { type: 'geojson', data: state.cellsGeojson });
        map.addLayer({
          id: 'cells-fill',
          type: 'fill',
          source: 'cells-src',
          paint: {
            'fill-color': ['interpolate', ['linear'], ['get', 'risk_score'], 0.0, '#2f8a4c', 0.35, '#d99b26', 0.65, '#c43b2d', 1.0, '#7d150e'],
            'fill-opacity': 0.56,
            'fill-outline-color': 'rgba(20,30,25,0.22)',
          },
        }, beforePads);
      }
    }

    // 3. Paddocks & Zones (D5)
    if (state.paddocksGeojson) {
      if (!map.getSource('pads-src')) {
        const beforeDung = map.getLayer('dung-pts') ? 'dung-pts' : undefined;
        map.addSource('pads-src', { type: 'geojson', data: state.paddocksGeojson });
        map.addLayer({
          id: 'zones-fill',
          type: 'fill',
          source: 'pads-src',
          filter: ['==', ['get', 'feature_kind'], 'zone'],
          paint: {
            'fill-color': ['match', ['get', 'zone_type'], 'water', '#2f7fc1', 'wet_area', '#4fa3d1', 'shade', '#245937', '#888'],
            'fill-opacity': 0.28,
          },
        }, beforeDung);
        map.addLayer({
          id: 'pads-line',
          type: 'line',
          source: 'pads-src',
          filter: ['==', ['get', 'feature_kind'], 'paddock'],
          paint: { 'line-color': '#122018', 'line-width': 2.5 },
        }, beforeDung);
        state.padMarkers.forEach((mk) => mk.remove());
        state.padMarkers = [];
        state.paddocksGeojson.features
          .filter((f) => f.properties.feature_kind === 'paddock')
          .forEach((f) => {
            const ring = f.geometry.coordinates[0];
            const cx = ring.reduce((s, p) => s + p[0], 0) / ring.length;
            const cy = ring.reduce((s, p) => s + p[1], 0) / ring.length;
            const el = document.createElement('div');
            el.textContent = f.properties.paddock_id;
            el.style.cssText = 'background:rgba(255,255,255,0.88);color:#122018;font:600 12px IBM Plex Mono,monospace;padding:1px 6px;border-radius:4px;border:1px solid #122018;pointer-events:none;';
            const mk = new maplibregl.Marker({ element: el }).setLngLat([cx, cy]).addTo(map);
            state.padMarkers.push(mk);
          });
      }
    }

    // 4. Dung Detections
    if (state.dungGeojson) {
      if (map.getSource('dung-src')) {
        map.getSource('dung-src').setData(state.dungGeojson);
      } else {
        map.addSource('dung-src', { type: 'geojson', data: state.dungGeojson });
        map.addLayer({
          id: 'dung-pts',
          type: 'circle',
          source: 'dung-src',
          paint: { 'circle-radius': 3.5, 'circle-color': '#7c4d2b', 'circle-stroke-color': '#fff', 'circle-stroke-width': 1 },
        });
      }
    }

    applyLayerVisibility();
  }

  function renderKpis(ov) {
    $('kPad').textContent = ov.active_paddock || '—';
    $('kHighPct').textContent = `${ov.high_risk_pct}%`;
    $('kGrass').textContent = `${ov.mean_grass_cm} cm`;
    const act = (ov.sheep_categories.action || 0) + (ov.sheep_categories.critical || 0);
    $('kSheep').textContent = `${ov.n_sheep} total (${act} flagged)`;
    $('kDec').textContent = ov.open_decisions;
    $('kRmse').textContent = ov.latest_rmse_cm !== null ? `${ov.latest_rmse_cm} cm` : '—';
  }

  async function refreshOverviewKpis() {
    const qDate = state.selectedDate ? `?date=${state.selectedDate}` : '';
    const ov = await api(`/api/overview${qDate}`);
    state.overview = ov;
    renderKpis(ov);
  }

  async function loadAll(keepDate = false) {
    const qDate = keepDate && state.selectedDate ? `?date=${state.selectedDate}` : '';
    const ov = await api(`/api/overview${qDate}`);
    state.overview = ov;
    if (!keepDate || !state.selectedDate) state.selectedDate = ov.selected_date;

    const dp = $('datePicker');
    dp.min = ov.date_range.min || '';
    dp.max = ov.date_range.max || '';
    dp.value = state.selectedDate || '';

    const fsel = $('flightSelect');
    if (!fsel.options.length && ov.flights.length) {
      ov.flights.forEach((f) => {
        const o = document.createElement('option');
        o.value = f.flight_id;
        o.textContent = `${f.flight_id} (${f.date_utc.slice(0, 10)})`;
        fsel.appendChild(o);
      });
      state.selectedFlightId = ov.flights[0].flight_id;
    }

    renderKpis(ov);

    const [cells, pads, dung] = await Promise.all([
      api(`/api/map/cells?date=${state.selectedDate}`),
      api('/api/map/paddocks'),
      api(`/api/map/dung?flight_id=${state.selectedFlightId || ''}`),
    ]);
    state.cellsGeojson = cells;
    state.paddocksGeojson = pads;
    state.dungGeojson = dung;

    const fl = getSelectedFlight();
    if (fl) {
      $('droneSourceNote').textContent = `Source: ${fl.source_note} · GSD ${fl.gsd_cm} cm · R²=${fl.chm_r2} · CRS=${fl.crs}`;
      if (fl.bbox) {
        $('gmLat').value = ((fl.bbox[1] + fl.bbox[3]) / 2).toFixed(6);
        $('gmLon').value = ((fl.bbox[0] + fl.bbox[2]) / 2).toFixed(6);
      }
      initMap(fl.bbox);
    }
    updateMapSources();

    await Promise.all([loadDecisions(), loadFlock(), loadAudit(), loadHypothesis(), loadSettings(), loadCloudInspect(), loadAnalytics()]);
  }

  async function loadDecisions() {
    const status = $('decFilter').value || 'all';
    const data = await api(`/decisions?status=${status}`);
    const list = data.decisions || [];
    if (!list.length) {
      $('decisionList').innerHTML = '<div class="card hint">No decisions match this filter.</div>';
      return;
    }
    $('decisionList').innerHTML = list.map((d) => {
      const cls = d.category || d.urgency || '';
      return `
        <article class="dec-card ${cls}">
          <div class="dec-top">
            <strong>${d.type} ${d.visual_id ? `· Sheep ${d.visual_id}` : `· ${d.from_paddock} → ${d.to_paddock}`}</strong>
            <span class="pill ${d.status}">${d.status}</span>
          </div>
          <div class="hint mono">${d.decision_id} · ${d.created_utc.slice(0, 16).replace('T', ' ')} UTC</div>
          <div class="notif-box">${d.notification_text || ''}</div>
          <div class="dec-actions">
            <button type="button" class="btn sm primary" onclick="window._actDecision('${d.decision_id}', 'confirmed')">Confirm</button>
            <button type="button" class="btn sm" onclick="window._rejectDecision('${d.decision_id}')">Reject</button>
            <select onchange="window._setVetOutcome('${d.decision_id}', this.value)">
              <option value="">Vet outcome label...</option>
              <option value="clinical_parasitism" ${d.vet_outcome === 'clinical_parasitism' ? 'selected' : ''}>clinical_parasitism</option>
              <option value="subclinical_parasitism" ${d.vet_outcome === 'subclinical_parasitism' ? 'selected' : ''}>subclinical_parasitism</option>
              <option value="healthy" ${d.vet_outcome === 'healthy' ? 'selected' : ''}>healthy</option>
              <option value="other_cause" ${d.vet_outcome === 'other_cause' ? 'selected' : ''}>other_cause</option>
            </select>
          </div>
          <details>
            <summary class="hint" style="cursor:pointer">Spec 5.3 JSON Payload</summary>
            <pre class="code-box">${JSON.stringify(d.payload_json, null, 2)}</pre>
          </details>
        </article>
      `;
    }).join('');
  }

  window._actDecision = async (id, status) => {
    try {
      await api(`/decisions/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status }) });
      await Promise.all([loadDecisions(), refreshOverviewKpis(), loadCloudInspect()]);
      showToast(`Decision ${id} marked ${status}.`);
    } catch (err) {
      showToast(err.message, true);
    }
  };
  window._rejectDecision = async (id) => {
    const reason = prompt('Enter rejection reason (audit log):', 'Paddock fence under repair');
    if (reason === null) return;
    try {
      await api(`/decisions/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: 'rejected', reject_reason: reason }) });
      await Promise.all([loadDecisions(), refreshOverviewKpis(), loadCloudInspect()]);
      showToast(`Decision ${id} rejected.`);
    } catch (err) {
      showToast(err.message, true);
    }
  };
  window._setVetOutcome = async (id, outcome) => {
    if (!outcome) return;
    try {
      await api(`/decisions/${id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: 'done', vet_outcome: outcome }) });
      await Promise.all([loadDecisions(), refreshOverviewKpis(), loadCloudInspect()]);
      showToast(`Decision ${id} closed with vet label: ${outcome}.`);
    } catch (err) {
      showToast(err.message, true);
    }
  };

  async function loadFlock() {
    const data = await api('/api/animals');
    state.animals = data.animals || [];
    renderFlockTable();
    const sel = $('sbEid');
    if (sel && !sel.options.length && state.animals.length) {
      state.animals.forEach((a) => {
        const o = document.createElement('option');
        o.value = a.eid;
        o.textContent = `${a.visual_id} (${a.category || 'normal'}, PCV ${a.pcv_pct ?? '-'}%)`;
        sel.appendChild(o);
      });
    }
  }

  function renderFlockTable() {
    const q = ($('sheepSearch').value || '').trim().toLowerCase();
    const rows = state.animals.filter((a) => !q || a.visual_id.toLowerCase().includes(q) || a.eid.toLowerCase().includes(q));
    $('sheepTableBody').innerHTML = rows.map((a) => `
      <tr class="clickable" onclick="window._openSheep('${a.eid}')">
        <td><b>${a.visual_id}</b></td>
        <td class="mono">${a.eid}</td>
        <td class="num">${a.pcv_pct ?? '—'}</td>
        <td class="num">${a.fec_epg ?? '—'}</td>
        <td class="num">${a.famacha ?? '—'}</td>
        <td class="num">${a.points ?? '—'}</td>
        <td><span class="pill ${a.category || 'normal'}">${a.category || 'normal'}</span></td>
      </tr>
    `).join('');
  }

  window._openSheep = async (eid) => {
    try {
      state.selectedEid = eid;
      const d = await api(`/animals/${eid}/status`);
      const a = d.animal;
      const lat = d.latest_sample || {};
      const factors = (lat.top_factors || []).map((f) => `<li>${f}</li>`).join('');
      $('sheepCardBody').innerHTML = `
        <div class="panel-head">
          <div><h3>Sheep ${a.visual_id} · EID ${a.eid}</h3><div class="hint">${a.breed} · ${a.status} · Group ${a.group_id}</div></div>
          <span class="pill ${lat.category || 'normal'}">${lat.category || 'normal'} (${lat.points ?? 0} pts)</span>
        </div>
        <ul>${factors || '<li>No risk factors flagged.</li>'}</ul>
        <canvas id="sheepChart" class="sheep-chart"></canvas>
        <h3>Sampling History</h3>
        <div class="table-wrap" style="max-height:180px">
          <table>
            <thead><tr><th>Date</th><th class="num">PCV %</th><th class="num">Hb</th><th class="num">Alb</th><th class="num">FEC</th><th class="num">FAM</th><th>Cat</th></tr></thead>
            <tbody>
              ${d.samples.map((s) => `<tr><td class="mono">${s.sampled_at.slice(0, 10)}</td><td class="num">${s.pcv_pct}</td><td class="num">${s.hb_g_l ?? '—'}</td><td class="num">${s.alb_g_l ?? '—'}</td><td class="num">${s.fec_epg ?? '—'}</td><td class="num">${s.famacha ?? '—'}</td><td>${s.category}</td></tr>`).join('')}
            </tbody>
          </table>
        </div>
      `;
      drawSheepChart(d.samples);
    } catch (err) {
      showToast(err.message, true);
    }
  };

  function drawSheepChart(samples) {
    const cv = $('sheepChart');
    if (!cv || !samples.length) return;
    const ctx = cv.getContext('2d');
    const w = cv.clientWidth || 460;
    const h = 180;
    cv.width = w; cv.height = h;
    ctx.clearRect(0, 0, w, h);
    const pad = 34;
    const xStep = samples.length > 1 ? (w - 2 * pad) / (samples.length - 1) : 0;
    const yPcv = (v) => h - pad - ((Math.max(10, Math.min(38, v)) - 10) / 28) * (h - 2 * pad);

    ctx.strokeStyle = '#c43b2d'; ctx.setLineDash([4, 3]);
    ctx.beginPath(); ctx.moveTo(pad, yPcv(19)); ctx.lineTo(w - pad, yPcv(19)); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = '#c43b2d'; ctx.font = '11px IBM Plex Mono';
    ctx.fillText('PCV 19% Action', pad + 4, yPcv(19) - 4);

    ctx.strokeStyle = '#1f6f5b'; ctx.lineWidth = 2.5;
    ctx.beginPath();
    samples.forEach((s, i) => {
      const x = pad + (samples.length > 1 ? i * xStep : (w - 2 * pad) / 2);
      const y = yPcv(s.pcv_pct);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.stroke();

    samples.forEach((s, i) => {
      const x = pad + (samples.length > 1 ? i * xStep : (w - 2 * pad) / 2);
      const y = yPcv(s.pcv_pct);
      ctx.fillStyle = '#1f6f5b'; ctx.beginPath(); ctx.arc(x, y, 4, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#1a261f'; ctx.fillText(`${s.pcv_pct}%`, x - 12, y - 8);
      ctx.fillStyle = '#58665e'; ctx.fillText(s.sampled_at.slice(5, 10), x - 16, h - 10);
    });
  }

  async function loadAudit() {
    const data = await api('/api/audit');
    $('auditBody').innerHTML = (data.audits || []).map((a) => `
      <tr>
        <td class="mono">${a.created_utc.slice(0, 19).replace('T', ' ')}</td>
        <td>${a.dataset_type}</td>
        <td class="mono">${a.filename}</td>
        <td class="num">${a.total_rows}</td>
        <td class="num">${a.accepted_rows}</td>
        <td class="num" style="color:${a.rejected_rows > 0 ? 'var(--crit)' : 'inherit'}">${a.rejected_rows}</td>
        <td class="mono">${(a.errors_json || []).map((e) => `Row ${e.row} (${e.field}): ${e.message}`).join('; ') || '—'}</td>
      </tr>
    `).join('');
  }

  async function loadHypothesis() {
    const h = await api('/api/hypothesis');
    $('hypKpis').innerHTML = `
      <div><div class="hint">Paired Samples</div><div class="k-val mono">${h.n_pairs}</div></div>
      <div><div class="hint">Estimate β_h</div><div class="k-val mono">${h.beta_h ?? '—'}</div></div>
      <div><div class="hint">95% CI</div><div class="k-val mono">${h.ci_95 ? `${h.ci_95[0]} … ${h.ci_95[1]}` : '—'}</div></div>
      <div><div class="hint">p-value</div><div class="k-val mono">${h.p_value ?? '—'}</div></div>
    `;
    const box = $('hypVerdict');
    box.textContent = h.message || '';
    box.className = `verdict-box ${h.verdict === 'supported' ? 'supported' : ''}`;
  }

  async function loadSettings() {
    const cfg = await api('/api/settings');
    $('cfg_wh').value = cfg.risk_model.w_h;
    $('cfg_ww').value = cfg.risk_model.w_w;
    $('cfg_wk').value = cfg.risk_model.w_k;
    $('cfg_href').value = cfg.risk_model.h_ref;
    $('cfg_rhigh').value = cfg.risk_model.risk_high;
    $('cfg_pcvact').value = cfg.sheep_scoring.pcv_action;
    $('cfg_mode').value = cfg.sheep_scoring.rule_mode;
  }

  function upsertChart(canvasId, config) {
    if (typeof Chart === 'undefined') return;
    const cv = $(canvasId);
    if (!cv) return;
    if (state.charts[canvasId]) {
      const ch = state.charts[canvasId];
      ch.data = config.data;
      ch.options = config.options;
      ch.update();
    } else {
      state.charts[canvasId] = new Chart(cv.getContext('2d'), config);
    }
  }

  async function loadAnalytics() {
    const qDate = state.selectedDate ? `?date=${state.selectedDate}` : '';
    const d = await api(`/api/analytics/timeseries${qDate}`);

    // 1. Flock PCV % (Mean & P10 + Action/Critical threshold lines)
    const br = d.blood_rounds || [];
    const brLabels = br.map((r) => r.date);
    upsertChart('chPcv', {
      type: 'line',
      data: {
        labels: brLabels,
        datasets: [
          { label: 'Mean PCV %', data: br.map((r) => r.pcv_mean), borderColor: '#1f6f5b', backgroundColor: 'rgba(31,111,91,0.12)', tension: 0.25, borderWidth: 2.5, pointRadius: 4 },
          { label: '10th Percentile PCV %', data: br.map((r) => r.pcv_p10), borderColor: '#c28112', borderDash: [5, 4], tension: 0.25, borderWidth: 2, pointRadius: 3 },
          { label: 'Action 19%', data: brLabels.map(() => 19), borderColor: '#c43b2d', borderDash: [3, 3], borderWidth: 1.5, pointRadius: 0 },
          { label: 'Critical 15%', data: brLabels.map(() => 15), borderColor: '#7d150e', borderDash: [2, 4], borderWidth: 1.2, pointRadius: 0 },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } } },
        scales: { y: { min: 10, max: 35, title: { display: true, text: 'PCV %' } } },
      },
    });

    // 2. Mean FEC & Flagged Sheep
    upsertChart('chFec', {
      type: 'bar',
      data: {
        labels: brLabels,
        datasets: [
          { type: 'line', label: 'Mean FEC (EPG)', data: br.map((r) => r.fec_mean), borderColor: '#7c4d2b', backgroundColor: '#7c4d2b', yAxisID: 'y', tension: 0.25, borderWidth: 2.5 },
          { type: 'bar', label: 'Flagged Sheep (Action/Critical)', data: br.map((r) => r.flagged_count), backgroundColor: 'rgba(196,59,45,0.55)', yAxisID: 'y1' },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } } },
        scales: {
          y: { position: 'left', beginAtZero: true, title: { display: true, text: 'EPG' } },
          y1: { position: 'right', beginAtZero: true, grid: { drawOnChartArea: false }, title: { display: true, text: 'Sheep' } },
        },
      },
    });

    // 3. Weather & Soil Moisture (TimescaleDB Daily)
    const w = d.weather || [];
    const wLabels = w.map((r) => r.date.slice(5));
    upsertChart('chWeather', {
      type: 'bar',
      data: {
        labels: wLabels,
        datasets: [
          { type: 'line', label: 'Temp (°C)', data: w.map((r) => r.t_mean), borderColor: '#c28112', borderWidth: 2, pointRadius: 1, yAxisID: 'y', tension: 0.2 },
          { type: 'line', label: 'Soil Moisture (%)', data: w.map((r) => r.soil_moist_mean), borderColor: '#1f6f5b', borderWidth: 1.8, pointRadius: 1, yAxisID: 'y', tension: 0.2 },
          { type: 'bar', label: 'Rain (mm)', data: w.map((r) => r.precip_sum), backgroundColor: 'rgba(47,127,193,0.55)', yAxisID: 'y1' },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } } },
        scales: {
          x: { ticks: { maxTicksLimit: 10 } },
          y: { position: 'left', title: { display: true, text: '°C / %' } },
          y1: { position: 'right', beginAtZero: true, grid: { drawOnChartArea: false }, title: { display: true, text: 'mm' } },
        },
      },
    });

    // 4. Pasture Risk (p80 & +7d Forecast) vs Mean Grass Height
    const pd = d.pasture_daily || [];
    const pdLabels = pd.map((r) => r.date.slice(5));
    upsertChart('chPasture', {
      type: 'line',
      data: {
        labels: pdLabels,
        datasets: [
          { label: 'Risk p80 (%)', data: pd.map((r) => +(r.p80_risk * 100).toFixed(1)), borderColor: '#c43b2d', borderWidth: 2, pointRadius: 1, yAxisID: 'y', tension: 0.2 },
          { label: '7-Day Forecast p80 (%)', data: pd.map((r) => +(r.p80_7d_risk * 100).toFixed(1)), borderColor: '#c28112', borderDash: [4, 3], borderWidth: 1.8, pointRadius: 0, yAxisID: 'y', tension: 0.2 },
          { label: 'Mean Grass Height (cm)', data: pd.map((r) => r.mean_h_cm), borderColor: '#2f8a4c', borderWidth: 2.2, pointRadius: 1, yAxisID: 'y1', tension: 0.2 },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } } },
        scales: {
          x: { ticks: { maxTicksLimit: 10 } },
          y: { position: 'left', min: 0, max: 100, title: { display: true, text: 'Risk %' } },
          y1: { position: 'right', min: 0, max: 18, grid: { drawOnChartArea: false }, title: { display: true, text: 'cm' } },
        },
      },
    });

    // 5. Paddock Comparison (Selected Date)
    const ps = d.paddock_snapshot || [];
    upsertChart('chPaddocks', {
      type: 'bar',
      data: {
        labels: ps.map((r) => r.paddock_id),
        datasets: [
          { label: 'Median Grass (cm)', data: ps.map((r) => r.h_med_cm), backgroundColor: '#2f8a4c', yAxisID: 'y1' },
          { label: 'Risk p80 (%)', data: ps.map((r) => r.risk_p80_pct), backgroundColor: '#c43b2d', yAxisID: 'y' },
          { label: '7d Forecast p80 (%)', data: ps.map((r) => r.risk_7d_p80_pct), backgroundColor: '#c28112', yAxisID: 'y' },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } } },
        scales: {
          y: { position: 'left', min: 0, max: 100, title: { display: true, text: 'Risk %' } },
          y1: { position: 'right', min: 0, max: 20, grid: { drawOnChartArea: false }, title: { display: true, text: 'cm' } },
        },
      },
    });

    // 6. Spec 4.3 Linear Regression: ShortGrassDays vs delta_PCV
    const hyp = d.hypothesis || {};
    const pts = (hyp.points || []).map((p) => ({ x: p.short_grass_days, y: p.delta_pcv }));
    const fit = hyp.linear_fit;
    let linePts = [];
    if (fit && pts.length) {
      const xs = pts.map((p) => p.x);
      const minX = Math.min(...xs);
      const maxX = Math.max(...xs);
      const x1 = minX === maxX ? Math.max(0, minX - 1) : minX;
      const x2 = minX === maxX ? maxX + 1 : maxX;
      linePts = [
        { x: x1, y: +(fit.slope * x1 + fit.intercept).toFixed(2) },
        { x: x2, y: +(fit.slope * x2 + fit.intercept).toFixed(2) },
      ];
    }
    upsertChart('chRegression', {
      type: 'scatter',
      data: {
        datasets: [
          {
            label: `Paired Samples (n=${pts.length})`,
            data: pts,
            backgroundColor: 'rgba(31,111,91,0.65)',
            pointRadius: 4,
          },
          {
            type: 'line',
            label: fit ? `Linear Fit (slope=${fit.slope}, β_h=${hyp.beta_h ?? '—'})` : 'Linear Fit',
            data: linePts,
            borderColor: '#c43b2d',
            borderWidth: 2.2,
            pointRadius: 0,
            fill: false,
          },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { size: 11 } } } },
        scales: {
          x: { title: { display: true, text: 'Short-Grass Exposure Days [S−42; S−14]' } },
          y: { title: { display: true, text: 'ΔPCV (points)' } },
        },
      },
    });
  }

  async function loadCloudInspect() {
    const c = await api('/api/cloud/inspect');
    $('s3Body').innerHTML = (c.s3_objects || []).map((o) => `
      <tr>
        <td class="mono">${o.key}</td>
        <td class="num">${(o.size_bytes / 1024).toFixed(1)}</td>
        <td><a href="${o.http_url}" target="_blank" rel="noopener">Open</a></td>
      </tr>
    `).join('');
    $('dbCounts').innerHTML = Object.entries(c.db_table_counts || {}).map(([k, v]) => `
      <div class="count-tile"><div class="hint mono">${k}</div><div class="k-val mono">${v}</div></div>
    `).join('');
  }

  function activateTab(tabName) {
    const btn = document.querySelector(`.tab[data-tab="${tabName}"]`);
    const panel = $(`tab-${tabName}`);
    if (!btn || !panel) return;
    document.querySelectorAll('.tab').forEach((b) => b.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach((p) => p.classList.remove('active'));
    btn.classList.add('active');
    panel.classList.add('active');
    if (tabName === 'flock' && !state.selectedEid && state.animals.length) {
      window._openSheep(state.animals[0].eid);
    }
  }

  // Event listeners
  document.querySelectorAll('.qa-tab').forEach((btn) => btn.addEventListener('click', () => {
    document.querySelectorAll('.qa-tab').forEach((b) => b.classList.remove('active'));
    document.querySelectorAll('.qa-panel').forEach((p) => p.classList.remove('active'));
    btn.classList.add('active');
    const panel = $(`qa-${btn.dataset.qa}`);
    if (panel) panel.classList.add('active');
  }));

  document.querySelectorAll('.tab').forEach((btn) => btn.addEventListener('click', () => {
    activateTab(btn.dataset.tab);
  }));

  ['lyOrtho', 'lyChm', 'lyPaddocks', 'lyDung'].forEach((id) => {
    $(id).addEventListener('change', applyLayerVisibility);
  });
  $('lyRisk').addEventListener('change', () => {
    if ($('lyRisk').checked) $('lyForecast').checked = false;
    applyLayerVisibility();
  });
  $('lyForecast').addEventListener('change', () => {
    if ($('lyForecast').checked) $('lyRisk').checked = false;
    applyLayerVisibility();
  });

  $('flightSelect').addEventListener('change', async () => {
    try {
      state.selectedFlightId = $('flightSelect').value;
      state.dungGeojson = await api(`/api/map/dung?flight_id=${state.selectedFlightId}`);
      updateMapSources();
      const fl = getSelectedFlight();
      if (fl) {
        $('droneSourceNote').textContent = `Source: ${fl.source_note} · GSD ${fl.gsd_cm} cm · R²=${fl.chm_r2} · CRS=${fl.crs}`;
        showToast(`Switched map to flight ${fl.flight_id}`);
      }
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('datePicker').addEventListener('change', async () => {
    try {
      state.selectedDate = $('datePicker').value;
      await loadAll(true);
      showToast(`Loaded pasture state for ${state.selectedDate}`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('fitBtn').addEventListener('click', () => {
    const fl = getSelectedFlight();
    if (fl && fl.bbox && state.map) {
      state.map.fitBounds([[fl.bbox[0], fl.bbox[1]], [fl.bbox[2], fl.bbox[3]]], { padding: 30 });
    }
  });

  $('runPipelineBtn').addEventListener('click', async () => {
    $('runPipelineBtn').disabled = true;
    try {
      await api(`/api/pipeline/run?date=${state.selectedDate || ''}`, { method: 'POST' });
      await loadAll(true);
      showToast('06:00 risk & decision pipeline completed.');
    } catch (err) {
      showToast(err.message, true);
    } finally {
      $('runPipelineBtn').disabled = false;
    }
  });

  $('decFilter').addEventListener('change', () => loadDecisions().catch((err) => showToast(err.message, true)));
  $('sheepSearch').addEventListener('input', renderFlockTable);

  $('demoRound3Btn').addEventListener('click', async () => {
    $('demoRound3Btn').disabled = true;
    try {
      const res = await api('/api/demo/upload-round3', { method: 'POST' });
      $('ingestResult').style.display = 'block';
      $('ingestResult').textContent = JSON.stringify(res, null, 2);
      await loadAll(true);
      showToast(`Round 3 ingested: ${res.accepted_rows} accepted, ${res.rejected_rows} rejected.`);
    } catch (err) {
      showToast(err.message, true);
    } finally {
      $('demoRound3Btn').disabled = false;
    }
  });

  $('bloodUploadForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const fd = new FormData();
      fd.append('file', $('bloodFile').files[0]);
      const res = await api('/blood-samples', { method: 'POST', body: fd });
      $('ingestResult').style.display = 'block';
      $('ingestResult').textContent = JSON.stringify(res, null, 2);
      await loadAll(true);
      showToast(`CSV uploaded: ${res.accepted_rows} accepted, ${res.rejected_rows} rejected.`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('singleBloodForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const payload = {
        eid: $('sbEid').value,
        sampled_date: $('sbDate').value,
        pcv_pct: parseFloat($('sbPcv').value),
        fec_epg: $('sbFec').value ? parseInt($('sbFec').value, 10) : null,
        famacha: $('sbFam').value ? parseInt($('sbFam').value, 10) : null,
        hb_g_l: $('sbHb').value ? parseFloat($('sbHb').value) : null,
      };
      const res = await api('/api/blood-sample', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      $('ingestResult').style.display = 'block';
      $('ingestResult').textContent = JSON.stringify(res, null, 2);
      await loadAll(true);
      showToast(`Blood sample saved (${res.sample.category.toUpperCase()}, ${res.sample.points} pts). Charts updated!`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('grassForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const gDate = $('gmDate').value || state.selectedDate || '2026-07-18';
      const payload = {
        date_utc: `${gDate}T09:00:00Z`,
        pasture_id: 'PA1',
        paddock_id: $('gmPad').value,
        lat: parseFloat($('gmLat').value),
        lon: parseFloat($('gmLon').value),
        height_cm: parseFloat($('gmHeight').value),
        method: 'sward_stick',
        operator: 'mobile_user',
      };
      const res = await api('/grass-measurements', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      $('ingestResult').style.display = 'block';
      $('ingestResult').textContent = JSON.stringify(res, null, 2);
      await loadAll(true);
      showToast(`Grass height (${payload.height_cm} cm in ${payload.paddock_id}) saved. Map & charts updated!`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('singleWeatherForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const payload = {
        date: $('swDate').value,
        t_mean: parseFloat($('swTemp').value),
        precip_mm: parseFloat($('swRain').value),
        soil_moist_pct: parseFloat($('swSm').value),
      };
      const res = await api('/api/weather', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      $('ingestResult').style.display = 'block';
      $('ingestResult').textContent = JSON.stringify(res, null, 2);
      state.selectedDate = payload.date;
      await loadAll(true);
      showToast(`Weather day ${payload.date} saved to TimescaleDB. Charts & risks updated!`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('singleGrazingForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const payload = {
        group_id: 'G1',
        paddock_id: $('sgPad').value,
        in_date: $('sgIn').value,
        out_date: $('sgOut').value,
        head_count: parseInt($('sgHeads').value, 10),
      };
      const res = await api('/api/grazing-move', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      $('ingestResult').style.display = 'block';
      $('ingestResult').textContent = JSON.stringify(res, null, 2);
      await loadAll(true);
      showToast(`Grazing move to ${payload.paddock_id} saved. Charts & map updated!`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $('saveSettingsBtn').addEventListener('click', async () => {
    $('saveSettingsBtn').disabled = true;
    try {
      await api('/api/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          risk_model: {
            w_h: parseFloat($('cfg_wh').value),
            w_w: parseFloat($('cfg_ww').value),
            w_k: parseFloat($('cfg_wk').value),
            h_ref: parseFloat($('cfg_href').value),
            risk_high: parseFloat($('cfg_rhigh').value),
          },
          sheep_scoring: {
            pcv_action: parseFloat($('cfg_pcvact').value),
            rule_mode: $('cfg_mode').value,
          },
        }),
      });
      await loadAll(true);
      showToast('Model weights saved and all risks recomputed.');
    } catch (err) {
      showToast(err.message, true);
    } finally {
      $('saveSettingsBtn').disabled = false;
    }
  });

  // Boot
  const urlTab = new URLSearchParams(window.location.search).get('tab');
  if (urlTab) activateTab(urlTab);
  refreshHealth();
  loadAll(false)
    .then(() => {
      if (urlTab === 'flock' && state.animals.length) {
        window._openSheep(state.animals[0].eid);
      }
    })
    .catch((err) => showToast(`Failed to load dashboard: ${err.message}`, true));
})();
