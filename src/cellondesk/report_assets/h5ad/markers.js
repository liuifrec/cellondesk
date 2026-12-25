// Loaded only for H5AD inspections with a requested, resolved panel.
function initializeMarkers(panel) {
  const {features, row_indices: rows, matrix_source: source} = panel;
  const groupSelect = $('marker-group'), orderSelect = $('marker-sort');
  const featureSelect = $('marker-feature'), mapSelect = $('marker-embedding');
  const fields = embeddingMetadata.columns;
  const positions = rows.map(row => rowLookup.get(row));
  const sampleIndex = new Map(rows.map((row, i) => [row, i]));
  let groups = [], page = 0;
  const pageSize = 18;
  const mode = $('marker-mode'), guide = $('marker-guide'), dotGuide = guide.textContent;
  // A percentage matrix makes sparse measurements legible even when the
  // corresponding dots would occupy only a few pixels.
  const nonzero = features.reduce((n, f) => n + f.values.filter(v => Number.isFinite(v) && v !== 0).length, 0);
  const finite = features.reduce((n, f) => n + f.values.filter(Number.isFinite).length, 0);
  if (finite && nonzero / finite < 0.10) mode.value = 'fraction';
  const label = value => value === undefined ? 'All rows' : displayLabel(value);
  option(groupSelect, 'All rows', '');
  fields.forEach((field, i) => option(groupSelect, field.name + (field.kind === 'numeric' ? ' · exact' : ''), i));
  const preferred = fields.findIndex(f => f.name === data.likely_annotation);
  const fallback = fields.findIndex(f => f.kind === 'categorical');
  if (preferred >= 0 || fallback >= 0) groupSelect.value = String(preferred >= 0 ? preferred : fallback);
  const matches = tableHead($('marker-matches'), ['Requested', 'Matched', 'Field', 'Variable row (0-based)']);
  features.forEach((f, i) => {
    option(featureSelect, f.label, i);
    tableRow(matches, [f.requested, f.label, f.field, f.index]);
  });
  data.embeddings.forEach((item, i) => option(mapSelect, item.key, i));
  const spatial = data.embeddings.findIndex(item => /^(x_)?spatial$/i.test(item.key));
  if (spatial >= 0) mapSelect.value = String(spatial);
  $('marker-map-card').hidden = !data.embeddings.length;
  $('marker-scope').textContent = (rows.length < data.n_obs ? 'Sampled · ' : 'All rows · ') + source + '  /  ' + features.length + ' markers  /  ' + fmt(rows.length) + ' of ' + fmt(data.n_obs) + ' rows';
  $('marker-notes').textContent = [
    rows.length < data.n_obs ? 'Deterministic sample. Rare groups may be missed.' : 'All observation rows included.',
    'Stored values from ' + source + ' are shown without transformation. Units and normalization are unknown unless documented by the source.',
    'Nonzero includes negative values. Missing measurements are excluded from means and fractions. Missing group labels stay separate.',
    'These summaries describe rows, without inferring cell identities, independent replicates or differential expression.',
  ].join(' ');
  panel.warnings.forEach(warning => $('marker-warnings').appendChild(element('li', warning)));

  function summarize(indices, feature) {
    let n = 0, nonzero = 0, mean = 0;
    for (const i of indices) {
      const v = feature.values[i];
      if (!Number.isFinite(v)) continue;
      n++;
      if (v !== 0) nonzero++;
      // Avoid overflowing the sum for large but finite measurements.
      mean = mean * ((n - 1) / n) + v / n;
    }
    return {n, nonzero, mean: n ? mean : null};
  }
  function regroup() {
    const field = fields[groupSelect.value], buckets = new Map();
    positions.forEach((pos, i) => {
      const key = field?.values[pos];
      if (!buckets.has(key)) buckets.set(key, []);
      buckets.get(key).push(i);
    });
    groups = [...buckets].map(([key, indices]) => ({
      key, count: indices.length, stats: features.map(feature => summarize(indices, feature)),
    }));
    page = 0;
    draw();
  }
  function ramp(target, range) {
    target.replaceChildren();
    if (!range) { target.textContent = 'No finite values'; return; }
    if (range[0] === range[1]) { target.textContent = fmt(range[0]) + ' (constant)'; return; }
    const strip = element('span', undefined, 'color-scale');
    strip.style.background = 'linear-gradient(90deg,' + [0, .5, 1].map(numericColor).join(',') + ')';
    target.append(element('span', fmt(range[0])), strip, element('span', fmt(range[1])));
  }
  function dot(fraction, color) {
    const mark = element('span', undefined, 'marker-dot');
    mark.style.width = mark.style.height = (fraction ? Math.max(2, 24 * Math.sqrt(fraction)) : 6) + 'px';
    mark.style.background = fraction ? color : 'transparent';
    return mark;
  }
  for (const f of [.25, .5, 1]) $('marker-sizes').append(dot(f, '#6c9294'), element('span', (100*f) + '%'));

  function drawMap(index) {
    const item = data.embeddings[mapSelect.value];
    if (!item) return;
    const canvas = $('marker-canvas'), ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const feature = features[index], points = [];
    item.row_indices.forEach((row, i) => {
      const pos = sampleIndex.get(row);
      if (pos !== undefined) points.push([...item.sampled_points[i], feature.values[pos]]);
    });
    const values = points.map(p => p[2]), range = extent(values);
    const finite = values.filter(Number.isFinite).length;
    ramp($('marker-map-scale'), range);
    canvas.setAttribute('aria-label', feature.label + ' on ' + item.key + ', ' + points.length + ' points');
    $('marker-map-note').textContent = fmt(points.length) + ' / ' + fmt(rows.length) + ' marker rows with finite coordinates. ' +
      fmt(points.length - finite) + ' missing values in gray. ' +
      (/^(x_)?spatial$/i.test(item.key) ? 'Stored coordinates, y up. Tissue orientation and registration unknown.' : 'First two stored dimensions, y up.');
    if (!points.length) return;
    const xs = extent(points.map(p => p[0])), ys = extent(points.map(p => p[1]));
    const divisor = Math.max(1, ...xs.map(Math.abs), ...ys.map(Math.abs));
    const width = xs[1]/divisor - xs[0]/divisor, height = ys[1]/divisor - ys[0]/divisor;
    const fit = Math.min((canvas.width-60)/width, (canvas.height-60)/height);
    const scale = Number.isFinite(fit) ? fit : 1;
    const radius = Math.max(4, Math.min(9, 225 / Math.sqrt(points.length)));
    points.sort((a, b) => (a[2] ?? -Infinity) - (b[2] ?? -Infinity));
    for (const [x, y, value] of points) {
      ctx.fillStyle = value === null ? '#a2abae' : numericColor(fraction(value, ...range));
      ctx.beginPath();
      ctx.arc(canvas.width/2 + (x/divisor - xs[0]/divisor - width/2)*scale,
              canvas.height/2 - (y/divisor - ys[0]/divisor - height/2)*scale, radius, 0, Math.PI*2);
      ctx.fill();
    }
  }
  function select(index) {
    featureSelect.value = String(index);
    if (orderSelect.value === 'mean') page = 0;
    draw();
  }
  function draw() {
    const index = Number(featureSelect.value);
    const dots = mode.value === 'dot', percent = mode.value === 'fraction';
    const range = extent(groups.flatMap(group => group.stats.map(s => percent ?
      (s.n ? 100 * s.nonzero / s.n : null) : s.mean)));
    $('marker-size-label').hidden = $('marker-sizes').hidden = !dots;
    $('marker-unit').textContent = percent ? 'Nonzero %' : 'Mean';
    guide.textContent = dots ? dotGuide :
      (percent ? 'Percent of finite values unequal to zero.' : 'Arithmetic mean including zeros.') +
      ' Color spans all groups and markers. A dash means no finite values.';
    ramp($('marker-scale'), range);
    const sort = orderSelect.value;
    if (sort === 'label') groups.sort((a,b) => label(a.key).localeCompare(label(b.key), 'en', {numeric:true}));
    else if (sort === 'mean') groups.sort((a,b) => (b.stats[index].mean ?? -Infinity) - (a.stats[index].mean ?? -Infinity));
    else groups.sort((a,b) => b.count - a.count);
    const table = $('marker-plot');
    const body = tableHead(table, [fields[groupSelect.value]?.name || 'Group', 'Rows', ...features.map(f => f.label)]);
    features.forEach((feature, i) => {
      const button = element('button', feature.label);
      button.setAttribute('aria-pressed', String(i === index));
      button.addEventListener('click', () => {
        select(i);
        table.tHead.rows[0].cells[i+2].firstChild.focus({preventScroll:true});
      });
      table.tHead.rows[0].cells[i+2].replaceChildren(button);
    });
    const first = page * pageSize;
    $('marker-paging').hidden = groups.length <= pageSize;
    $('marker-page').textContent = (first+1) + '–' + Math.min(first+pageSize, groups.length) + ' of ' + fmt(groups.length) + ' groups';
    $('marker-prev').disabled = !page;
    $('marker-next').disabled = first + pageSize >= groups.length;
    $('marker-detail').textContent = !groups.length ? 'No observation rows.' : '';
    groups.slice(first, first+pageSize).forEach((group, j) => {
      const tr = tableRow(body, [label(group.key), fmt(group.count)]);
      group.stats.forEach(({n, nonzero, mean}, i) => {
        const cell = tr.insertCell(), btn = element('button');
        if (i === index) cell.className = 'active';
        const detail = [label(group.key), features[i].label, 'Mean ' + fmt(mean),
          fmt(nonzero) + ' nonzero / ' + fmt(n) + ' finite (' + pct(nonzero, n) + ')',
          fmt(group.count - n) + ' missing'].join(' · ');
        const show = () => { $('marker-detail').textContent = detail; };
        if (!j && i === index) show();
        btn.title = detail;
        btn.setAttribute('aria-label', detail);
        if (!n) btn.textContent = '—';
        else if (dots) btn.appendChild(dot(nonzero / n, numericColor(fraction(mean, ...range))));
        else {
          const value = percent ? 100 * nonzero / n : mean;
          const t = fraction(value, ...range);
          btn.textContent = percent ? (value > 0 && value < 0.05 ? '<0.1' : value.toFixed(1)) : fmt(value);
          btn.style.background = numericColor(t);
          btn.style.color = t >= .62 ? 'white' : '#092f36';
          btn.className = 'marker-number';
        }
        btn.addEventListener('mouseenter', show);
        btn.addEventListener('focus', show);
        btn.addEventListener('click', () => { select(i); show(); });
        cell.appendChild(btn);
      });
    });
    drawMap(index);
  }

  function exportCSV() {
    // Quote every field; prefix potentially active spreadsheet text only.
    const quote = value => {
      const prefix = typeof value === 'string' && /^\s*[=+@-]/.test(value) ? "'" : '';
      return '"' + prefix + String(value ?? '').replaceAll('"', '""') + '"';
    };
    const lines = ['matrix,group_field,group_value,group_missing,marker,matched_field,var_index,group_rows,finite,missing,nonzero,fraction_nonzero,mean,inspected_rows,total_rows'];
    for (const group of groups) {
      group.stats.forEach(({n, nonzero, mean}, i) => {
        const f = features[i];
        lines.push([source, fields[groupSelect.value]?.name, group.key, group.key === null,
          f.label, f.field, f.index, group.count, n, group.count-n, nonzero, n ? nonzero/n : null,
          mean, rows.length, data.n_obs].map(quote).join(','));
      });
    }
    const url = URL.createObjectURL(new Blob(['\uFEFF' + lines.join('\r\n') + '\r\n'], {type:'text/csv;charset=utf-8'}));
    const link = element('a');
    link.href = url; link.download = 'marker-groups.csv'; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }
  $('marker-download').addEventListener('click', exportCSV);
  groupSelect.addEventListener('change', regroup);
  mode.addEventListener('change', draw);
  orderSelect.addEventListener('change', () => { page = 0; draw(); });
  featureSelect.addEventListener('change', () => select(Number(featureSelect.value)));
  mapSelect.addEventListener('change', () => drawMap(Number(featureSelect.value)));
  $('marker-prev').addEventListener('click', () => { page--; draw(); });
  $('marker-next').addEventListener('click', () => { page++; draw(); });
  $('marker-expand').addEventListener('click', () => {
    embeddingSelect.value = mapSelect.value;
    colorSelect.value = String(markerStart + Number(featureSelect.value));
    highlighted = undefined;
    drawEmbedding();
    activateTab($('tab-embeddings'));
  });
  regroup();
  activateTab($('tab-markers'));
}
initializeMarkers(data.marker_panel);
