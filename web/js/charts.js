/* Charts: stacked single-axis panels with a shared crosshair, binary activity
   lanes, and sparklines.  No dual axes anywhere - a second unit gets its own
   panel sharing the x axis. */
(function (global) {
  'use strict';

  const NS = 'http://www.w3.org/2000/svg';
  const PAD_R = 14, PAD_T = 12, PAD_B = 18;

  // The viewBox is sized in real pixels so text is never stretched.
  function widthOf(container, fallback) {
    const width = container.clientWidth || container.getBoundingClientRect().width;
    return Math.max(320, Math.round(width || fallback || 720));
  }

  function svgEl(name, attrs) {
    const node = document.createElementNS(NS, name);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v !== null && v !== undefined) node.setAttribute(k, v);
    });
    return node;
  }

  function niceTicks(min, max, count) {
    if (!isFinite(min) || !isFinite(max)) return [0, 1];
    if (min === max) { min -= 0.5; max += 0.5; }
    const span = max - min;
    const raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag)
      .find((s) => s >= raw) || 10 * mag;
    const start = Math.floor(min / step) * step;
    const ticks = [];
    for (let v = start; v <= max + step * 0.5; v += step) ticks.push(Number(v.toFixed(6)));
    return ticks;
  }

  function timeLabel(ts) {
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  /* ----------------------------------------------------------- panels */
  const PANEL_GAP = 26;            // room for the next panel's title

  function panels(container, config) {
    const points = (config.points || []).filter((p) => p && p.ts);
    const W = widthOf(container);
    const PAD_L = 56;
    container.innerHTML = '';

    const panelDefs = config.panels || [];
    const heights = panelDefs.map((p) => p.height || 120);
    const total = heights.reduce((a, b) => a + b, 0) + PAD_T + PAD_B
      + (panelDefs.length - 1) * PANEL_GAP;

    const svg = svgEl('svg', {
      viewBox: `0 0 ${W} ${total}`,
      style: `height:${total}px`,
      role: 'img'
    });
    container.appendChild(svg);

    if (points.length < 2) {
      svg.appendChild(svgEl('rect', { x: 0, y: 0, width: W, height: total, fill: 'transparent' }));
      const text = svgEl('text', {
        x: W / 2, y: total / 2, 'text-anchor': 'middle',
        fill: 'var(--text-3)', 'font-size': 13
      });
      text.textContent = 'collecting data…';
      svg.appendChild(text);
      return;
    }

    const t0 = points[0].ts;
    const t1 = points[points.length - 1].ts;
    const xOf = (ts) => PAD_L + (W - PAD_L - PAD_R) * ((ts - t0) / Math.max(1e-6, t1 - t0));

    const panelState = [];
    let cursor = PAD_T;

    panelDefs.forEach((panel, index) => {
      const height = heights[index];
      const top = cursor;
      const bottom = cursor + height;
      cursor = bottom + PANEL_GAP;

      const values = [];
      panel.series.forEach((s) => points.forEach((p) => {
        const v = p[s.key];
        if (typeof v === 'number' && isFinite(v)) values.push(v);
      }));
      let min = panel.min !== undefined ? panel.min : Math.min(...values);
      let max = panel.max !== undefined ? panel.max : Math.max(...values);
      if (!isFinite(min) || !isFinite(max)) { min = 0; max = 1; }
      const pad = (max - min) * 0.12 || 0.5;
      min -= pad; max += pad;
      if (panel.min !== undefined) min = panel.min;
      if (panel.max !== undefined) max = panel.max;
      const yOf = (v) => bottom - (bottom - top) * ((v - min) / Math.max(1e-9, max - min));

      // grid + y labels
      niceTicks(min, max, 3).forEach((tick) => {
        if (tick < min || tick > max) return;
        const y = yOf(tick);
        svg.appendChild(svgEl('line', {
          x1: PAD_L, x2: W - PAD_R, y1: y, y2: y,
          stroke: 'var(--border-soft)', 'stroke-width': 1
        }));
        const label = svgEl('text', {
          x: PAD_L - 8, y: y + 3.5, 'text-anchor': 'end',
          fill: 'var(--text-3)', 'font-size': 10, 'font-family': 'var(--mono)'
        });
        label.textContent = tick;
        svg.appendChild(label);
      });

      const unit = svgEl('text', {
        x: PAD_L, y: top - 2, fill: 'var(--text-3)', 'font-size': 10,
        'letter-spacing': '0.08em'
      });
      unit.textContent = panel.label;
      svg.appendChild(unit);

      // series paths
      panel.series.forEach((s) => {
        let d = '';
        let open = false;
        points.forEach((p) => {
          const v = p[s.key];
          if (typeof v !== 'number' || !isFinite(v)) { open = false; return; }
          const x = xOf(p.ts), y = yOf(v);
          if (!open) { d += `M${x.toFixed(1)},${y.toFixed(1)}`; open = true; }
          else if (s.type === 'step') d += `H${x.toFixed(1)}V${y.toFixed(1)}`;
          else d += `L${x.toFixed(1)},${y.toFixed(1)}`;
        });
        if (!d) return;
        if (s.fill) {
          const area = svgEl('path', {
            d: `${d}L${xOf(points[points.length - 1].ts).toFixed(1)},${bottom}L${xOf(points[0].ts).toFixed(1)},${bottom}Z`,
            fill: s.color, opacity: 0.12
          });
          svg.appendChild(area);
        }
        svg.appendChild(svgEl('path', {
          d, fill: 'none', stroke: s.color, 'stroke-width': 2,
          'stroke-linejoin': 'round', 'stroke-linecap': 'round',
          'vector-effect': 'non-scaling-stroke'
        }));
      });

      panelState.push({ panel, top, bottom, yOf, min, max });
    });

    // x labels
    [0, 0.5, 1].forEach((fraction) => {
      const ts = t0 + (t1 - t0) * fraction;
      const label = svgEl('text', {
        x: xOf(ts), y: total - 4,
        'text-anchor': fraction === 0 ? 'start' : fraction === 1 ? 'end' : 'middle',
        fill: 'var(--text-3)', 'font-size': 10, 'font-family': 'var(--mono)'
      });
      label.textContent = timeLabel(ts);
      svg.appendChild(label);
    });

    // legend
    const legend = document.createElement('div');
    legend.className = 'legend';
    panelDefs.forEach((panel) => panel.series.forEach((s) => {
      legend.appendChild(Util.el('span', { class: 'item' }, [
        Util.el('span', { class: 'swatch', style: `background:${s.color}` }),
        Util.el('span', { text: s.label })
      ]));
    }));
    container.appendChild(legend);

    /* ------------------------------------------------------- crosshair */
    const crosshair = svgEl('line', {
      y1: PAD_T, y2: total - PAD_B, stroke: 'var(--accent)',
      'stroke-width': 1, 'stroke-dasharray': '3 3', opacity: 0
    });
    svg.appendChild(crosshair);
    const markers = [];
    panelState.forEach((state) => state.panel.series.forEach((s) => {
      const dot = svgEl('circle', { r: 4, fill: s.color, stroke: 'var(--surface-1)',
        'stroke-width': 2, opacity: 0 });
      svg.appendChild(dot);
      markers.push({ dot, state, series: s });
    }));

    const tooltip = document.createElement('div');
    tooltip.className = 'tooltip';
    container.appendChild(tooltip);

    function hide() {
      crosshair.setAttribute('opacity', 0);
      markers.forEach((m) => m.dot.setAttribute('opacity', 0));
      tooltip.classList.remove('show');
    }

    svg.addEventListener('pointerleave', hide);
    svg.addEventListener('pointermove', (event) => {
      const rect = svg.getBoundingClientRect();
      const ratio = (event.clientX - rect.left) / rect.width;
      const x = ratio * W;
      if (x < PAD_L || x > W - PAD_R) { hide(); return; }
      const ts = t0 + (t1 - t0) * ((x - PAD_L) / (W - PAD_L - PAD_R));
      let nearest = points[0];
      let best = Infinity;
      for (const p of points) {
        const distance = Math.abs(p.ts - ts);
        if (distance < best) { best = distance; nearest = p; }
      }
      const px = xOf(nearest.ts);
      crosshair.setAttribute('x1', px);
      crosshair.setAttribute('x2', px);
      crosshair.setAttribute('opacity', 1);

      const rows = [`<div class="head">${new Date(nearest.ts * 1000).toLocaleTimeString()}</div>`];
      markers.forEach((m) => {
        const value = nearest[m.series.key];
        if (typeof value !== 'number' || !isFinite(value)) {
          m.dot.setAttribute('opacity', 0);
          return;
        }
        m.dot.setAttribute('cx', px);
        m.dot.setAttribute('cy', m.state.yOf(value));
        m.dot.setAttribute('opacity', 1);
        rows.push(`<div class="row"><span class="k">${m.series.label}</span>` +
          `<span style="color:${m.series.color}">${value.toFixed(m.series.digits ?? 2)}` +
          `${m.series.unit ? ' ' + m.series.unit : ''}</span></div>`);
      });
      tooltip.innerHTML = rows.join('');
      tooltip.classList.add('show');
      const left = (px / W) * rect.width;
      tooltip.style.left = `${Math.min(rect.width - tooltip.offsetWidth - 6, Math.max(4, left + 12))}px`;
      tooltip.style.top = `${Math.max(4, event.clientY - rect.top - tooltip.offsetHeight - 10)}px`;
    });
  }

  /* ------------------------------------------------------------ lanes */
  function lanes(container, config) {
    const points = (config.points || []).filter((p) => p && p.ts);
    container.innerHTML = '';
    const defs = config.lanes || [];
    const W = widthOf(container);
    const PAD_L = 92;
    const laneHeight = 18, gap = 8;
    const height = PAD_T + defs.length * (laneHeight + gap) + PAD_B;
    const svg = svgEl('svg', {
      viewBox: `0 0 ${W} ${height}`, style: `height:${height}px`
    });
    container.appendChild(svg);
    if (points.length < 2) {
      const text = svgEl('text', { x: W / 2, y: height / 2, 'text-anchor': 'middle',
        fill: 'var(--text-3)', 'font-size': 13 });
      text.textContent = 'collecting data…';
      svg.appendChild(text);
      return;
    }
    const t0 = points[0].ts, t1 = points[points.length - 1].ts;
    const xOf = (ts) => PAD_L + (W - PAD_L - PAD_R) * ((ts - t0) / Math.max(1e-6, t1 - t0));

    defs.forEach((lane, index) => {
      const y = PAD_T + index * (laneHeight + gap);
      svg.appendChild(svgEl('rect', {
        x: PAD_L, y, width: W - PAD_L - PAD_R, height: laneHeight,
        fill: 'var(--surface-3)', rx: 3
      }));
      const label = svgEl('text', {
        x: PAD_L - 8, y: y + laneHeight / 2 + 3.5, 'text-anchor': 'end',
        fill: 'var(--text-2)', 'font-size': 10
      });
      label.textContent = lane.label;
      svg.appendChild(label);

      let runStart = null;
      points.forEach((point, i) => {
        const on = Number(point[lane.key]) > 0;
        if (on && runStart === null) runStart = point.ts;
        const last = i === points.length - 1;
        if ((!on || last) && runStart !== null) {
          const end = on && last ? point.ts : point.ts;
          const x = xOf(runStart);
          const width = Math.max(1.5, xOf(end) - x);
          svg.appendChild(svgEl('rect', {
            x, y: y + 1, width, height: laneHeight - 2, rx: 2,
            fill: lane.color, opacity: 0.85
          }));
          runStart = null;
        }
      });
    });

    [0, 0.5, 1].forEach((fraction) => {
      const ts = t0 + (t1 - t0) * fraction;
      const text = svgEl('text', {
        x: xOf(ts), y: height - 4,
        'text-anchor': fraction === 0 ? 'start' : fraction === 1 ? 'end' : 'middle',
        fill: 'var(--text-3)', 'font-size': 10, 'font-family': 'var(--mono)'
      });
      text.textContent = timeLabel(ts);
      svg.appendChild(text);
    });
  }

  /* -------------------------------------------------------- sparkline */
  function spark(container, values, color, options) {
    const opts = options || {};
    container.innerHTML = '';
    const data = (values || []).filter((v) => typeof v === 'number' && isFinite(v));
    if (data.length < 2) return;
    const w = 200, h = 34;
    const min = Math.min(...data), max = Math.max(...data);
    const span = (max - min) || 1;
    const svg = svgEl('svg', { viewBox: `0 0 ${w} ${h}`, preserveAspectRatio: 'none',
      style: 'height:34px' });
    const d = data.map((v, i) => {
      const x = (i / (data.length - 1)) * w;
      const y = h - 3 - ((v - min) / span) * (h - 6);
      return `${i ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`;
    }).join('');
    if (opts.fill !== false) {
      svg.appendChild(svgEl('path', { d: `${d}L${w},${h}L0,${h}Z`, fill: color, opacity: 0.14 }));
    }
    svg.appendChild(svgEl('path', { d, fill: 'none', stroke: color, 'stroke-width': 1.5,
      'vector-effect': 'non-scaling-stroke', 'stroke-linejoin': 'round' }));
    container.appendChild(svg);
  }

  /* ------------------------------------------- governor profile figure */
  function governor(container, profile, state) {
    container.innerHTML = '';
    const p = profile || {};
    const stage1s = p.stage1_seconds || 10;
    const stage2s = p.stage2_seconds || 20;
    const cool = p.cooldown_seconds || 300;
    const total = stage1s + stage2s + cool;
    const h = 72, top = 12, bottom = h - 10;
    const W = widthOf(container);
    const PAD_L = 44;
    const svg = svgEl('svg', { viewBox: `0 0 ${W} ${h}`, style: `height:${h}px` });
    const xOf = (s) => PAD_L + (W - PAD_L - PAD_R) * (s / total);
    const peak = Math.max(10, p.stage1_percent || 75);
    const scale = Math.ceil(peak / 25) * 25;          // 25, 50, 75 or 100
    const yOf = (pct) => bottom - (bottom - top) * (pct / scale);

    const ticks = [0, Math.round(scale / 2), peak];
    Array.from(new Set(ticks)).forEach((pct) => {
      const y = yOf(pct);
      svg.appendChild(svgEl('line', { x1: PAD_L, x2: W - PAD_R, y1: y, y2: y,
        stroke: 'var(--border-soft)' }));
      const text = svgEl('text', { x: PAD_L - 8, y: y + 3.5, 'text-anchor': 'end',
        fill: 'var(--text-3)', 'font-size': 10, 'font-family': 'var(--mono)' });
      text.textContent = `${pct}%`;
      svg.appendChild(text);
    });

    const segments = [
      { from: 0, to: stage1s, pct: p.stage1_percent || 75, key: 'stage1',
        color: 'var(--series-2)', label: `${p.stage1_percent || 75}% / ${stage1s}s` },
      { from: stage1s, to: stage1s + stage2s, pct: p.stage2_percent || 50, key: 'stage2',
        color: 'var(--series-4)', label: `${p.stage2_percent || 50}% / ${stage2s}s` },
      { from: stage1s + stage2s, to: total, pct: 0, key: 'cooldown',
        color: 'var(--series-1)', label: `off / ${Math.round(cool)}s` }
    ];
    segments.forEach((segment) => {
      const x = xOf(segment.from), width = xOf(segment.to) - x;
      const y = yOf(segment.pct);
      const active = state && state.state === segment.key;
      svg.appendChild(svgEl('rect', {
        x, y: Math.min(y, bottom), width, height: Math.max(2, bottom - y) || 3,
        fill: segment.color, opacity: active ? 0.9 : 0.3, rx: 2
      }));
    });
    container.appendChild(svg);

    // Labels go in a legend under the figure: stage 1 is ~2 % of the width,
    // so a label centred on it would collide with its neighbour.
    const legend = document.createElement('div');
    legend.className = 'stage-legend';
    [['Stage 1', segments[0]], ['Stage 2', segments[1]], ['Cooldown', segments[2]]]
      .forEach(([name, segment]) => {
        const item = document.createElement('div');
        item.className = 'stage';
        item.setAttribute('data-active', String(Boolean(state && state.state === segment.key)));
        item.innerHTML = `${name}<b>${segment.label}</b>`;
        legend.appendChild(item);
      });
    container.appendChild(legend);
  }

  global.Charts = { panels, lanes, spark, governor };
})(window);
