/* Thin REST client plus a few shared helpers. */
(function (global) {
  'use strict';

  async function request(method, path, body) {
    const options = { method, headers: { 'Accept': 'application/json' } };
    if (body !== undefined) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    let payload = null;
    try { payload = await response.json(); } catch (_) { payload = null; }
    if (!response.ok) {
      const message = (payload && payload.error) || `${response.status} ${response.statusText}`;
      const error = new Error(message);
      error.status = response.status;
      error.payload = payload;
      throw error;
    }
    return payload;
  }

  const Api = {
    status: () => request('GET', '/api/status'),
    live: () => request('GET', '/api/live'),
    series: (minutes) => request('GET', `/api/series?minutes=${minutes}`),
    events: (limit) => request('GET', `/api/events?limit=${limit || 200}`),

    getConfig: () => request('GET', '/api/config'),
    patchConfig: (patch) => request('POST', '/api/config', patch),
    replaceSection: (section, value) => request('POST', '/api/config/section', { section, value }),
    resetConfig: (section) => request('POST', '/api/config/reset', { section }),

    setMode: (mode) => request('POST', '/api/mode', { mode }),
    estop: (reason) => request('POST', '/api/estop', { reason }),
    clearEstop: () => request('POST', '/api/estop/clear'),
    allOff: (reason) => request('POST', '/api/all-off', { reason }),
    command: (device, action, payload) => request('POST', '/api/command', { device, action, payload: payload || {} }),

    resetDutyProfile: () => request('POST', '/api/peltier/duty-profile/reset'),

    startCycle: (fresh) => request('POST', '/api/cycle/start', { fresh: fresh !== false }),
    stopCycle: (reason) => request('POST', '/api/cycle/stop', { reason }),
    shutdown: (reason) => request('POST', '/api/shutdown', { confirm: true, reason }),

    startRun: () => request('POST', '/api/run/start'),
    resetRun: () => request('POST', '/api/run/reset'),
    schedules: () => request('GET', '/api/schedules'),

    readSensors: () => request('POST', '/api/sensors/read'),
    readPh: (samples) => request('GET', `/api/sensors/ph${samples ? '?samples=' + samples : ''}`),
    calibratePh: (points) => request('POST', '/api/sensors/ph/calibrate', { points }),
    clearPhCalibration: () => request('POST', '/api/sensors/ph/calibration/clear'),

    logs: () => request('GET', '/api/logs'),
    rotateLog: () => request('POST', '/api/logs/rotate'),
    writeSample: () => request('POST', '/api/logs/sample'),
    pruneLogs: () => request('POST', '/api/logs/prune')
  };

  /* ------------------------------------------------------------ helpers */
  const Util = {
    fmt(value, digits, unit) {
      if (value === null || value === undefined || Number.isNaN(value)) return '—';
      const text = Number(value).toFixed(digits === undefined ? 1 : digits);
      return unit ? `${text} ${unit}` : text;
    },
    duration(seconds) {
      if (seconds === null || seconds === undefined) return '—';
      const s = Math.max(0, Math.round(seconds));
      if (s < 60) return `${s} s`;
      if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
      const h = Math.floor(s / 3600);
      return `${h}h ${Math.floor((s % 3600) / 60)}m`;
    },
    clock(ts) {
      if (!ts) return '—';
      return new Date(ts * 1000).toLocaleTimeString();
    },
    stamp(ts) {
      if (!ts) return '—';
      return new Date(ts * 1000).toLocaleString();
    },
    get(object, dotted, fallback) {
      let node = object;
      for (const part of dotted.split('.')) {
        if (node === null || node === undefined || !(part in node)) return fallback;
        node = node[part];
      }
      return node === null || node === undefined ? fallback : node;
    },
    patchFor(dotted, value) {
      const patch = {};
      const parts = dotted.split('.');
      let node = patch;
      parts.slice(0, -1).forEach((part) => { node = node[part] = {}; });
      node[parts[parts.length - 1]] = value;
      return patch;
    },
    el(tag, attrs, children) {
      const node = document.createElement(tag);
      Object.entries(attrs || {}).forEach(([key, value]) => {
        if (value === null || value === undefined || value === false) return;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = value;
        else if (key === 'html') node.innerHTML = value;
        else if (key.startsWith('on') && typeof value === 'function') {
          node.addEventListener(key.slice(2).toLowerCase(), value);
        } else node.setAttribute(key, value);
      });
      (children || []).forEach((child) => {
        if (child) node.appendChild(typeof child === 'string'
          ? document.createTextNode(child) : child);
      });
      return node;
    }
  };

  global.Api = Api;
  global.Util = Util;
})(window);
