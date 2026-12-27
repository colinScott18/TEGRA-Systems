/* TEGRA Reactor dashboard - page routing, live polling and all page views. */
(function () {
  'use strict';

  const SERIES = {
    temp: 'var(--series-1)', humidity: 'var(--series-3)', pressure: 'var(--series-2)',
    ph: 'var(--series-5)', peltier: 'var(--series-2)', light: 'var(--series-4)',
    fans: 'var(--series-1)', dew: 'var(--series-6)', heatsink: 'var(--series-2)'
  };

  const PAGES = {
    dashboard: ['Dashboard', 'live readings and recording'],
    environment: ['Environment', 'the set points the engine holds during a cycle'],
    schedules: ['Schedules & pH', 'dosing phases and the waste cutoff'],
    status: ['Status report', 'every component, sensor and alarm'],
    manual: ['Manual control', 'drive each component yourself'],
    sensors: ['Sensors', 'calibration, offsets, alarms and wiring'],
    logs: ['Data logs', 'recorded sample files']
  };

  const state = {
    page: 'dashboard',
    stopped: false,
    transient: {},
    config: null,
    status: null,
    live: null,
    points: [],
    windowMinutes: 30,
    calPoints: [{ ph: 7.0, volts: null }, { ph: 4.0, volts: null }],
    editingField: null
  };

  const $ = (selector, scope) => (scope || document).querySelector(selector);
  const $$ = (selector, scope) => Array.from((scope || document).querySelectorAll(selector));

  /* ------------------------------------------------------------- toasts */
  function toast(message, kind) {
    const node = Util.el('div', { class: 'toast', 'data-kind': kind || 'info', text: message });
    $('#toasts').appendChild(node);
    setTimeout(() => {
      node.style.transition = 'opacity .25s';
      node.style.opacity = '0';
      setTimeout(() => node.remove(), 260);
    }, kind === 'error' ? 6000 : 3000);
  }

  async function act(promise, okMessage) {
    try {
      const result = await promise;
      if (okMessage) toast(okMessage, 'ok');
      await Promise.all([refreshStatus(), refreshConfig()]);
      return result;
    } catch (error) {
      toast(error.message || String(error), 'error');
      throw error;
    }
  }

  /* --------------------------------------------------------------- modal */
  function confirmDialog(options) {
    return new Promise((resolve) => {
      const backdrop = $('#modal-backdrop');
      $('#modal-title').textContent = options.title || 'Confirm';
      $('#modal-body').textContent = options.body || '';
      $('#modal-extra').innerHTML = '';
      if (options.points && options.points.length) {
        const list = Util.el('ul');
        options.points.forEach((point) => list.appendChild(Util.el('li', { text: point })));
        $('#modal-extra').appendChild(list);
      }
      if (options.node) $('#modal-extra').appendChild(options.node);
      const confirm = $('#modal-confirm');
      const cancel = $('#modal-cancel');
      confirm.textContent = options.confirmLabel || 'Confirm';
      cancel.textContent = options.cancelLabel || 'Cancel';
      confirm.className = `btn ${options.danger === false ? 'primary' : 'danger-solid'}`;

      const close = (result) => {
        backdrop.classList.remove('show');
        confirm.removeEventListener('click', onConfirm);
        cancel.removeEventListener('click', onCancel);
        backdrop.removeEventListener('mousedown', onBackdrop);
        document.removeEventListener('keydown', onKey);
        resolve(result);
      };
      const onConfirm = () => close(true);
      const onCancel = () => close(false);
      const onBackdrop = (event) => { if (event.target === backdrop) close(false); };
      const onKey = (event) => {
        if (event.key === 'Escape') close(false);
        if (event.key === 'Enter') close(true);
      };

      confirm.addEventListener('click', onConfirm);
      cancel.addEventListener('click', onCancel);
      backdrop.addEventListener('mousedown', onBackdrop);
      document.addEventListener('keydown', onKey);
      backdrop.classList.add('show');
      confirm.focus();
    });
  }

  function showShutdownScreen() {
    state.stopped = true;
    document.body.innerHTML =
      '<div style="height:100%;display:flex;flex-direction:column;align-items:center;' +
      'justify-content:center;gap:10px;text-align:center;padding:24px">' +
      '<div style="font-size:15px;letter-spacing:.18em;text-transform:uppercase;' +
      'color:#86D3FF">TEGRA Reactor</div>' +
      '<div style="font-size:14px">The control engine has shut down and every output is off.</div>' +
      '<div style="font-size:12px;color:#647386">You can close this window. ' +
      'Run <span style="font-family:monospace">python run.py</span> to start it again.</div>' +
      '</div>';
    setTimeout(() => { try { window.close(); } catch (_) { /* kiosk */ } }, 2500);
  }

  /* A poll must never pull the rug out from under the keyboard: if the user
     is in a field inside this container, leave the whole thing alone until
     they are done with it. */
  function holdsFocus(node) {
    const active = document.activeElement;
    if (!node || !active || active === document.body) return false;
    return node.contains(active)
      && /^(INPUT|SELECT|TEXTAREA)$/.test(active.tagName);
  }

  /* Values typed into transient controls (how long to run a pump, how many
     ounces to dose) belong to the operator, not to a render pass: they are
     kept here so a rebuild restores them instead of snapping back. */
  function transient(key, fallback) {
    if (state.transient[key] === undefined) state.transient[key] = fallback;
    return state.transient[key];
  }

  function transientInput(key, fallback, attrs) {
    const input = Util.el('input', Object.assign(
      { type: 'number', value: transient(key, fallback) }, attrs || {}));
    input.addEventListener('input', () => { state.transient[key] = input.value; });
    return input;
  }

  /* An alarm is only useful if you can read what it says: the sidebar pill
     opens the full text, which for a wiring or permission fault is the fix. */
  async function showAlarms() {
    const status = state.status;
    const alarms = (status && status.alarms) || [];
    const node = Util.el('div', { class: 'alarm-detail' });

    alarms.forEach((alarm) => {
      const item = Util.el('div', { class: 'item', 'data-level': alarm.level });
      item.appendChild(Util.el('div', { class: 'who' }, [
        Util.el('span', { text: alarm.label || alarm.key }),
        Util.el('em', { text: alarm.level })
      ]));
      item.appendChild(Util.el('p', { text: alarm.message }));
      node.appendChild(item);
    });

    if (status && status.estop) {
      const item = Util.el('div', { class: 'item', 'data-level': 'critical' });
      item.appendChild(Util.el('div', { class: 'who' }, [
        Util.el('span', { text: 'Emergency stop' }), Util.el('em', { text: 'latched' })
      ]));
      item.appendChild(Util.el('p', {
        text: `${status.estop_reason || 'engaged'} — clear it from the banner once `
            + 'the cause is dealt with.' }));
      node.insertBefore(item, node.firstChild);
    }

    const count = node.childElementCount;
    const ok = await confirmDialog({
      title: count
        ? `${count} thing${count > 1 ? 's need' : ' needs'} attention`
        : 'Nothing is wrong',
      body: count
        ? 'Each entry says which component reported it and what it reported.'
        : 'Every sensor is reading, no component is faulted and no limit is exceeded.',
      node: count ? node : null,
      confirmLabel: 'Open the status report',
      cancelLabel: 'Close',
      danger: false
    });
    if (ok) showPage('status');
  }

  /* -------------------------------------------------------------- router */
  function showPage(name) {
    state.page = name;
    const [title, sub] = PAGES[name] || [name, ''];
    $('#page-title').textContent = title;
    $('#page-sub').textContent = sub;
    $$('.page').forEach((page) => page.classList.toggle('active', page.id === `page-${name}`));
    $$('#tabs button').forEach((button) => {
      if (button.dataset.page === name) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
    if (name === 'status') loadEvents();
    if (name === 'logs') loadLogs();
    render();
  }

  /* ------------------------------------------------- config field binding */
  function bindConfigFields() {
    $$('[data-cfg]').forEach((input) => {
      input.addEventListener('focus', () => { state.editingField = input; });
      input.addEventListener('blur', () => {
        if (state.editingField === input) state.editingField = null;
      });
      const handler = async () => {
        const path = input.dataset.cfg;
        let value;
        if (input.type === 'checkbox') value = input.checked;
        else if (input.type === 'number') {
          value = input.value === '' ? 0 : Number(input.value);
          if (Number.isNaN(value)) return;
        } else value = input.value;
        try {
          state.config = await Api.patchConfig(Util.patchFor(path, value));
          applyConfigToFields();
          renderConfigDerived();
        } catch (error) {
          toast(`${path}: ${error.message}`, 'error');
        }
      };
      input.addEventListener('change', handler);
    });
  }

  function applyConfigToFields() {
    if (!state.config) return;
    $$('[data-cfg]').forEach((input) => {
      if (input === state.editingField) return;
      const value = Util.get(state.config, input.dataset.cfg, null);
      if (value === null) return;
      if (input.type === 'checkbox') input.checked = Boolean(value);
      else if (document.activeElement !== input) input.value = value;
    });
    const ds = Util.get(state.config, 'sensors.ds18b20', {});
    if ($('#ds-mod1') !== document.activeElement) {
      $('#ds-mod1').value = (ds.module1_ids || []).join(', ');
    }
    if ($('#ds-mod2') !== document.activeElement) {
      $('#ds-mod2').value = (ds.module2_ids || []).join(', ');
    }
    const interval = Util.get(state.config, 'logging.interval_s', 10);
    const unit = Number($('#log-interval-unit').value) || 1;
    if ($('#log-interval') !== document.activeElement) {
      $('#log-interval').value = Number((interval / unit).toFixed(4));
    }
    $('#log-enabled').checked = Boolean(Util.get(state.config, 'logging.enabled', true));
    $('#log-rotation').value = Util.get(state.config, 'logging.file_rotation', 'daily');
  }

  function renderGovernorFields() {
    if (!state.config) return;
    const box = $('#gov-warnings');
    if (!box) return;
    const d = Util.get(state.config, 'hardware.peltier.duty_cycle', {});
    const ceiling = Number(Util.get(state.config, 'hardware.peltier.abs_max_duty_percent', 75));
    const s1 = Number(d.stage1_percent || 0), t1 = Number(d.stage1_seconds || 0);
    const s2 = Number(d.stage2_percent || 0), t2 = Number(d.stage2_seconds || 0);
    const cool = Number(d.cooldown_seconds || 0);

    const onTime = t1 + t2;
    const period = onTime + cool;
    $('#gov-summary').textContent = period
      ? `${s1} % for ${t1} s, then ${s2} % for ${t2} s, then off for ${Util.duration(cool)} `
        + `— ${((onTime / period) * 100).toFixed(0)} % of the time under load.`
      : '';

    // Say what a setting means for the hardware; never silently accept or
    // silently refuse it.
    const notes = [];
    const worst = Math.max(s1, s2);
    if (worst > ceiling) {
      notes.push(['warning',
        `The absolute ceiling of ${ceiling} % overrides these stages: the Peltier `
        + `will never exceed ${ceiling} %.`]);
    }
    if (worst > 50) {
      notes.push(['warning',
        `Above the 50 % that Controllers/peltier_controller.py was written to `
        + `(ABS_MAX_DUTY). Make sure the heatsinks and supply suit ${worst} %.`]);
    }
    if (cool < 60 && onTime > 0) {
      notes.push(['serious',
        `A ${Util.duration(cool)} cooldown after ${Util.duration(onTime)} under load gives the `
        + 'hot side very little time to shed heat. The over-temperature cut-out is '
        + 'the only thing left between this and a cooked module.']);
    }
    if (cool === 0) {
      notes.push(['critical',
        'With no cooldown the governor never forces the output off: the Peltier '
        + 'can run at the stage 2 ceiling indefinitely.']);
    }
    box.innerHTML = '';
    if (notes.length) {
      const list = Util.el('div', { class: 'notice-list', style: 'margin-top:14px' });
      notes.forEach(([level, text]) => {
        list.appendChild(Util.el('div', { class: 'notice', 'data-level': level }, [
          Util.el('time', { text: level === 'warning' ? 'note' : level }),
          Util.el('span', { text })
        ]));
      });
      box.appendChild(list);
    }
  }

  function renderConfigDerived() {
    if (!state.config) return;
    renderGovernorFields();
    const oxygen = Util.get(state.config, 'environment.oxygen', {});
    const cycle = (oxygen.on_s || 0) + (oxygen.off_s || 0);
    $('#oxygen-duty').textContent = cycle
      ? `Cycle: ${Util.duration(oxygen.on_s)} on, ${Util.duration(oxygen.off_s)} off — ` +
        `${((oxygen.on_s / cycle) * 100).toFixed(0)} % of the time, ` +
        `${(86400 / cycle).toFixed(1)} cycles a day.`
      : '';
    const light = Util.get(state.config, 'environment.light', {});
    const [onH, onM] = String(light.on_time || '06:00').split(':').map(Number);
    const [offH, offM] = String(light.off_time || '22:00').split(':').map(Number);
    let hours = (offH * 60 + offM - onH * 60 - onM) / 60;
    if (hours < 0) hours += 24;
    $('#light-photoperiod').textContent =
      `Photoperiod: ${hours.toFixed(1)} h of light, ${(24 - hours).toFixed(1)} h of dark.`;
    renderScheduleCards();
    renderAlarmTable();
    renderCalPoints();
  }

  /* ------------------------------------------------------------ polling */
  async function refreshConfig() {
    try {
      state.config = await Api.getConfig();
      applyConfigToFields();
      renderConfigDerived();
    } catch (error) { /* transient */ }
  }

  async function refreshStatus() {
    if (state.stopped) return;
    try {
      state.status = await Api.status();
      renderHeader();
      if (state.page === 'status') renderStatusPage();
      if (state.page === 'manual') renderManual();
      if (state.page === 'sensors') renderSensors();
      if (state.page === 'schedules') renderScheduleCards();
      if (state.page === 'dashboard') renderDashboardSide();
    } catch (error) {
      const health = $('#side-health');
      if (health) {
        health.setAttribute('data-level', 'critical');
        health.lastElementChild.textContent = 'offline';
      }
    }
  }

  async function refreshLive() {
    if (state.stopped) return;
    try {
      state.live = await Api.live();
      if (state.page === 'dashboard') renderTiles();
      if (state.page === 'manual') renderManualLive();
    } catch (error) { /* transient */ }
  }

  async function refreshSeries() {
    if (state.stopped) return;
    try {
      const data = await Api.series(state.windowMinutes);
      state.points = data.points || [];
      if (state.page === 'dashboard') renderCharts();
      if (state.page === 'schedules') renderPhChart();
    } catch (error) { /* transient */ }
  }

  /* ------------------------------------------------------------- header */
  function renderHeader() {
    const status = state.status;
    if (!status) return;
    $('#brand-backend').textContent =
      status.backend.simulated ? 'simulated hardware' : 'live hardware';

    const mode = $('#hdr-mode');
    mode.lastElementChild.textContent = status.mode === 'manual' ? 'manual' : 'engine';
    mode.setAttribute('data-level', status.mode === 'manual' ? 'warning' : 'accent');

    const cycleOn = Boolean(status.cycle && status.cycle.active);
    const cycle = $('#hdr-cycle');
    cycle.lastElementChild.textContent = status.estop ? 'halted' : cycleOn ? 'cycle running' : 'cycle stopped';
    cycle.setAttribute('data-level', status.estop ? 'critical' : cycleOn ? 'good' : '');
    const cycleButton = $('#btn-cycle');
    cycleButton.textContent = cycleOn ? 'Stop cycle' : 'Start cycle';
    cycleButton.className = cycleOn ? 'btn danger' : 'btn primary';

    const worst = (status.alarms || []).reduce((acc, alarm) => {
      const rank = { warning: 1, serious: 2, critical: 3 }[alarm.level] || 0;
      return rank > acc.rank ? { rank, alarm } : acc;
    }, { rank: 0, alarm: null });
    const health = $('#side-health');
    if (status.estop) {
      health.setAttribute('data-level', 'critical');
      health.lastElementChild.textContent = 'emergency stop';
    } else if (worst.alarm) {
      health.setAttribute('data-level', worst.alarm.level);
      health.lastElementChild.textContent =
        `${status.alarms.length} alarm${status.alarms.length > 1 ? 's' : ''}`;
    } else {
      health.setAttribute('data-level', 'good');
      health.lastElementChild.textContent = 'all nominal';
    }
    $('#side-uptime').textContent = Util.duration(status.uptime_s);
    $('#side-loop').textContent = `${status.loop.last_ms.toFixed(1)} ms`;
    $('#side-samples').textContent = status.logging.samples_written.toLocaleString();

    const day = status.run.elapsed_days;
    $('#hdr-runday').textContent = day === null || day === undefined
      ? '—' : `${Math.floor(day)}d ${Math.floor((day % 1) * 24)}h`;
    const frame = status.sensors.frame;
    $('#hdr-temp').textContent = Util.fmt(frame.temp_c, 1, '°C');
    $('#hdr-rh').textContent = Util.fmt(frame.humidity_pct, 0, '%');
    $('#hdr-ph').textContent = Util.fmt(frame.ph, 2);

    $('#estop-banner').classList.toggle('show', Boolean(status.estop));
    $('#estop-reason').textContent = status.estop_reason || '';
    renderCycleCard(status);
    renderRunPanels(status);
  }

  function renderCycleCard(status) {
    const cycleOn = Boolean(status.cycle && status.cycle.active);
    const pill = $('#cycle-pill');
    pill.setAttribute('data-level', status.estop ? 'critical' : cycleOn ? 'good' : 'warning');
    pill.lastElementChild.textContent = status.estop ? 'halted'
      : cycleOn ? 'engine in control' : 'stopped';

    const started = status.run.started_at;
    const day = status.run.elapsed_days;
    const parts = [];
    if (status.cycle) {
      parts.push(status.cycle.environment ? 'chamber set points' : 'chamber left to you');
      parts.push(status.cycle.dosing ? 'dosing schedules' : 'dosing off');
      parts.push(status.cycle.ph_control ? 'pH cutoff armed' : 'pH cutoff off');
    }
    $('#cycle-headline').textContent = status.estop
      ? 'Emergency stop is active — clear it before starting a cycle.'
      : cycleOn
        ? `Running since ${started ? started.replace('T', ' ') : '—'}` +
          (day !== null && day !== undefined ? ` · day ${Math.floor(day)}` : '')
        : started
          ? `Stopped. The run clock from ${started.replace('T', ' ')} is kept, so you can resume it.`
          : 'The engine is not running a cycle.';
    $('#cycle-detail').textContent = cycleOn
      ? `Engine is handling: ${parts.join(' · ')}. ${state.status.mode === 'manual'
        ? 'MANUAL mode is on, so automatic control is suspended until you switch back to AUTO.' : ''}`
      : 'Set your parameters on the Environment and Schedules pages, then start the cycle — '
        + 'the engine runs every component for you. You can still take over any component '
        + 'from the Manual control page.';

    $('#btn-cycle-resume').disabled = cycleOn || !started || Boolean(status.estop);
    $('#btn-cycle-start2').disabled = cycleOn || Boolean(status.estop);
    $('#btn-cycle-stop').disabled = !cycleOn;
  }

  function renderRunPanels(status) {
    const envOn = Util.get(state.config, 'environment.enabled', false);
    const envPill = $('#env-state');
    envPill.setAttribute('data-level', envOn ? 'good' : 'warning');
    envPill.lastElementChild.textContent = envOn ? 'controlling' : 'standby';

    const phPill = $('#ph-state');
    const phOn = Util.get(state.config, 'ph_control.enabled', false);
    phPill.setAttribute('data-level',
      status.run.ph_stage && status.run.ph_stage !== 'idle' ? 'serious' : phOn ? 'good' : 'warning');
    phPill.lastElementChild.textContent = status.run.ph_stage && status.run.ph_stage !== 'idle'
      ? status.run.ph_stage : phOn ? 'armed' : 'off';

    // Which source the engine would serve the next replenishment from.
    const rPill = $('#replenish-pill');
    if (rPill) {
      const policy = Util.get(state.config, 'dosing.replenish_source', 'reuse_while_ph_ok');
      const source = (status.control_notes || {}).replenish_source;
      if (policy !== 'reuse_while_ph_ok') {
        rPill.setAttribute('data-level', 'warning');
        rPill.lastElementChild.textContent = 'separate schedules';
      } else if (source) {
        rPill.setAttribute('data-level', source === 'reuse' ? 'good' : 'warning');
        rPill.lastElementChild.textContent = source === 'reuse' ? 'reusing broth' : 'drawing fresh';
      } else {
        rPill.setAttribute('data-level', '');
        rPill.lastElementChild.textContent = 'waiting for the cycle';
      }
      const explain = $('#replenish-explain');
      if (explain) {
        explain.textContent = policy === 'reuse_while_ph_ok'
          ? ((status.control_notes || {}).dosing || 'The schedule on this page sets how much and how '
             + 'often; pH decides whether it comes from the reuse pump or the fresh one.')
          : 'The initial and reuse schedules each run on their own clock. pH plays no part in '
            + 'which pump serves a dose — it still triggers the dump to waste.';
      }
    }

    const info = $('#run-info');
    info.innerHTML = '';
    const day = status.run.elapsed_days;
    [['Run started', status.run.started_at ? status.run.started_at.replace('T', ' ') : 'not started'],
     ['Elapsed', day === null || day === undefined ? '—'
       : `${Math.floor(day)} days ${Math.floor((day % 1) * 24)} h`],
     ['Waste dumps (24 h)', status.run.dumps_24h],
     ['pH sequence', status.run.ph_stage || 'idle'],
     ['Dosing', Util.get(state.config, 'dosing.enabled', false) ? 'scheduled' : 'off'],
     ['Control note', (status.control_notes || {}).dosing || '—']
    ].forEach(([k, v]) => {
      info.appendChild(Util.el('dt', { text: k }));
      info.appendChild(Util.el('dd', { text: String(v) }));
    });
  }

  /* ---------------------------------------------------------- dashboard */
  function tile(label, value, unit, meta, sparkKey, color, barPercent) {
    const node = Util.el('div', { class: 'card tile' }, [
      Util.el('span', { class: 'label', text: label }),
      Util.el('div', { class: 'value' }, [
        Util.el('span', { text: String(value) }),
        unit ? Util.el('span', { class: 'unit', text: unit }) : null
      ]),
      Util.el('span', { class: 'meta', text: meta || '' })
    ]);
    const foot = Util.el('div', { class: 'foot' });
    if (barPercent !== undefined && barPercent !== null) {
      foot.appendChild(Util.el('div', { class: 'bar-track' }, [
        Util.el('div', {
          class: 'bar-fill',
          style: `width:${Math.max(0, Math.min(100, barPercent))}%` +
            (color ? `;background:${color}` : '')
        })
      ]));
      node.appendChild(foot);
    } else if (sparkKey) {
      const holder = Util.el('div', { class: 'spark' });
      foot.appendChild(holder);
      node.appendChild(foot);
      Charts.spark(holder, state.points.map((p) => p[sparkKey]), color);
    }
    return node;
  }

  function renderTiles() {
    const live = state.live;
    if (!live) return;
    const sensors = live.sensors;
    const actuators = live.actuators;
    const devices = live.devices || {};
    const peltier = devices.peltier || {};
    const governor = (peltier.governor || {});
    const container = $('#tiles');
    container.innerHTML = '';

    container.appendChild(tile('Temperature', Util.fmt(sensors.temp_c, 2), '°C',
      `SHT ${Util.fmt(sensors.temp_sht_c, 2)} · BMP ${Util.fmt(sensors.temp_bmp_c, 2)}`,
      'temp_c', SERIES.temp));
    container.appendChild(tile('Humidity', Util.fmt(sensors.humidity_pct, 1), '%',
      `dew point ${Util.fmt(sensors.dew_point_c, 1)} °C`, 'humidity_pct', SERIES.humidity));
    container.appendChild(tile('pH', Util.fmt(sensors.ph, 2), '',
      `${Util.fmt(sensors.ph_volts, 3)} V · cutoff ${Util.fmt(Util.get(state.config, 'ph_control.waste_cutoff_ph', 5.5), 2)}`,
      'ph', SERIES.ph));
    container.appendChild(tile('Pressure', Util.fmt(sensors.pressure_hpa, 1), 'hPa',
      sensors.altitude_m ? `≈ ${Util.fmt(sensors.altitude_m, 0)} m` : 'barometric',
      'pressure_hpa', SERIES.pressure));

    const direction = peltier.direction ? peltier.direction.toUpperCase() : 'OFF';
    container.appendChild(tile('Peltier', Util.fmt(peltier.duty_percent, 1), '%',
      `${direction} · ${governor.state || '—'} · ${Util.fmt(peltier.approx_volts, 1)} V`,
      null, SERIES.peltier, (peltier.duty_percent / 45) * 100));
    container.appendChild(tile('Light', Util.fmt(actuators.light_percent, 0), '%',
      peltier.fault ? '' : `channel ${devices.light ? devices.light.channel : '—'}`,
      null, SERIES.light, actuators.light_percent));
    container.appendChild(tile('Circulation fans', Util.fmt(actuators.circulation_fans_percent, 0), '%',
      `heatsink ${Util.fmt(sensors.heatsink_max_c, 1)} °C`, null, SERIES.fans,
      actuators.circulation_fans_percent));

    const pumps = actuators.pumps || {};
    const running = Object.entries(pumps).filter(([, p]) => p.on).map(([n]) => n);
    const dispensed = Object.values(pumps).reduce((a, p) => a + (p.dispensed_oz_total || 0), 0);
    container.appendChild(tile('Liquid handling',
      running.length ? running.join(' + ').toUpperCase() : 'IDLE', '',
      `${dispensed.toFixed(2)} oz moved in total`, null, SERIES.dew,
      running.length ? 100 : 0));
  }

  function renderCharts() {
    Charts.panels($('#chart-climate'), {
      points: state.points,
      panels: [
        { label: 'TEMPERATURE °C', height: 110, series: [
          { key: 'temp_c', label: 'Reactor', color: SERIES.temp, unit: '°C', digits: 2, fill: true },
          { key: 'dew_point_c', label: 'Dew point', color: SERIES.dew, unit: '°C', digits: 2 },
          { key: 'heatsink_max_c', label: 'Heatsink', color: SERIES.heatsink, unit: '°C', digits: 1 }
        ] },
        { label: 'HUMIDITY %', height: 90, min: 0, max: 100, series: [
          { key: 'humidity_pct', label: 'Humidity', color: SERIES.humidity, unit: '%', digits: 1, fill: true }
        ] }
      ]
    });

    Charts.panels($('#chart-ph'), {
      points: state.points,
      panels: [
        { label: 'pH', height: 110, series: [
          { key: 'ph', label: 'pH', color: SERIES.ph, digits: 3, fill: true }
        ] },
        { label: 'PRESSURE hPa', height: 90, series: [
          { key: 'pressure_hpa', label: 'Pressure', color: SERIES.pressure, unit: 'hPa', digits: 2 }
        ] }
      ]
    });

    Charts.panels($('#chart-actuators'), {
      points: state.points,
      panels: [
        { label: 'PELTIER DUTY %', height: 90, min: 0, max: 50, series: [
          { key: 'peltier_duty', label: 'Peltier', color: SERIES.peltier, unit: '%', digits: 1, type: 'step', fill: true }
        ] },
        { label: 'FANS & LIGHT %', height: 100, min: 0, max: 100, series: [
          { key: 'fans_pct', label: 'Fans', color: SERIES.fans, unit: '%', digits: 0, type: 'step' },
          { key: 'light_pct', label: 'Light', color: SERIES.light, unit: '%', digits: 0, type: 'step' }
        ] }
      ]
    });

    Charts.lanes($('#chart-activity'), {
      points: state.points,
      lanes: [
        { key: 'humidifier', label: 'Humidifier', color: 'var(--series-3)' },
        { key: 'oxygen_fan', label: 'Oxygen fan', color: 'var(--series-1)' },
        { key: 'peltier_fan', label: 'Heatsink fan', color: 'var(--series-2)' },
        { key: 'pump_initial', label: 'Initial pump', color: 'var(--series-6)' },
        { key: 'pump_reuse', label: 'Reuse pump', color: 'var(--series-4)' },
        { key: 'pump_waste', label: 'Waste pump', color: 'var(--series-5)' }
      ]
    });
  }

  function renderDashboardSide() {
    const status = state.status;
    if (!status) return;
    const log = status.logging;
    const pill = $('#log-state');
    pill.setAttribute('data-level', log.enabled ? 'good' : 'warning');
    pill.lastElementChild.textContent = log.enabled ? 'recording' : 'paused';

    const info = $('#log-info');
    info.innerHTML = '';
    [['File', log.current_file || '—'],
     ['Samples in file', log.samples_in_file],
     ['Written this session', log.samples_written],
     ['Interval', Util.duration(log.interval_s)],
     ['Chart points', log.buffer_points],
     ['Last error', log.last_error || 'none']].forEach(([k, v]) => {
      info.appendChild(Util.el('dt', { text: k }));
      info.appendChild(Util.el('dd', { text: String(v) }));
    });

    const notes = $('#control-notes');
    notes.innerHTML = '';
    const entries = Object.entries(status.control_notes || {});
    if (!entries.length) {
      notes.appendChild(Util.el('dd', { class: 'dim', text: 'no automatic control running' }));
    }
    entries.forEach(([key, value]) => {
      notes.appendChild(Util.el('dt', { text: key.replace(/_/g, ' ') }));
      notes.appendChild(Util.el('dd', { text: value }));
    });

    const list = $('#notice-list');
    list.innerHTML = '';
    (status.notices || []).slice(0, 20).forEach((notice) => {
      list.appendChild(Util.el('div', { class: 'notice', 'data-level': notice.level }, [
        Util.el('time', { text: Util.clock(notice.ts) }),
        Util.el('span', { text: notice.message })
      ]));
    });
    if (!(status.notices || []).length) {
      list.appendChild(Util.el('div', { class: 'notice', text: 'Nothing has happened yet.' }));
    }
  }

  /* --------------------------------------------------------- schedules */
  function renderScheduleCards() {
    if (!state.config) return;
    const container = $('#schedule-cards');
    // A phase's days, ounces and interval are typed in here: a poll must not
    // rebuild the card out from under them.
    if (holdsFocus(container)) return;
    const plans = (state.status && state.status.schedules) || {};
    container.innerHTML = '';

    ['initial', 'reuse'].forEach((name) => {
      const schedule = Util.get(state.config, `dosing.schedules.${name}`, { phases: [] });
      const plan = plans[name] || {};
      const card = Util.el('div', { class: 'card' });
      const header = Util.el('header', {}, [
        Util.el('h3', { text: `${name} pump schedule` }),
        Util.el('div', { class: 'spacer' }),
        Util.el('span', {
          class: 'pill',
          'data-level': plan.current ? 'good' : 'warning'
        }, [
          Util.el('span', { class: 'dot' }),
          Util.el('span', { text: plan.current ? plan.current.name : 'idle' })
        ])
      ]);
      card.appendChild(header);

      card.appendChild(Util.el('label', { class: 'inline' }, [
        (() => {
          const box = Util.el('input', { type: 'checkbox' });
          box.checked = Boolean(schedule.enabled);
          box.addEventListener('change', () => saveSchedule(name, { enabled: box.checked }));
          return box;
        })(),
        Util.el('span', { text: 'Run this schedule' })
      ]));

      const head = Util.el('div', { class: 'phase-row', style: 'margin-top:10px' }, [
        Util.el('span', { class: 'hint', text: 'Phase name' }),
        Util.el('span', { class: 'hint', text: 'Days' }),
        Util.el('span', { class: 'hint', text: 'Ounces' }),
        Util.el('span', { class: 'hint', text: 'Every (h)' }),
        Util.el('span', {})
      ]);
      card.appendChild(head);

      (schedule.phases || []).forEach((phase, index) => {
        const planPhase = (plan.phases || [])[index] || {};
        const inputs = {};
        const makeInput = (key, type, step) => {
          const input = Util.el('input', { type, step: step || 'any', value: phase[key] });
          input.addEventListener('change', () => {
            const phases = (Util.get(state.config, `dosing.schedules.${name}.phases`, []) || [])
              .map((p) => Object.assign({}, p));
            phases[index][key] = type === 'number' ? Number(input.value) : input.value;
            saveSchedule(name, { phases });
          });
          inputs[key] = input;
          return input;
        };
        const row = Util.el('div', {
          class: 'phase-row',
          style: planPhase.active ? 'outline:1px solid var(--accent-line);outline-offset:4px;border-radius:6px' : ''
        }, [
          makeInput('name', 'text'),
          makeInput('days', 'number', '0.5'),
          makeInput('amount_oz', 'number', '0.1'),
          makeInput('every_hours', 'number', '0.5'),
          Util.el('button', {
            class: 'btn small danger', text: '✕',
            onclick: () => {
              const phases = (Util.get(state.config, `dosing.schedules.${name}.phases`, []) || [])
                .filter((_, i) => i !== index);
              saveSchedule(name, { phases });
            }
          })
        ]);
        card.appendChild(row);
        if (planPhase.days !== undefined) {
          card.appendChild(Util.el('div', {
            class: 'hint',
            style: 'margin:-4px 0 8px',
            text: `days ${planPhase.start_day}–${planPhase.end_day}: ` +
              `${planPhase.doses_per_day ? planPhase.doses_per_day.toFixed(2) : 0} doses a day, ` +
              `${planPhase.total_oz ? planPhase.total_oz.toFixed(1) : 0} oz over the phase` +
              (planPhase.active ? ' — ACTIVE NOW' : '')
          }));
        }
      });

      card.appendChild(Util.el('div', { class: 'row', style: 'margin-top:6px' }, [
        Util.el('button', {
          class: 'btn small', text: 'Add a phase',
          onclick: () => {
            const phases = (Util.get(state.config, `dosing.schedules.${name}.phases`, []) || [])
              .map((p) => Object.assign({}, p));
            phases.push({ name: `Phase ${phases.length + 1}`, days: 7, amount_oz: 3, every_hours: 24 });
            saveSchedule(name, { phases });
          }
        }),
        (() => {
          const box = Util.el('label', { class: 'inline' }, [
            (() => {
              const input = Util.el('input', { type: 'checkbox' });
              input.checked = schedule.repeat_last_phase !== false;
              input.addEventListener('change', () =>
                saveSchedule(name, { repeat_last_phase: input.checked }));
              return input;
            })(),
            Util.el('span', { text: 'Keep repeating the last phase' })
          ]);
          return box;
        })()
      ]));

      const last = (state.status && state.status.run.doses || {})[name];
      card.appendChild(Util.el('p', {
        class: 'footnote',
        text: last
          ? `Last dose: ${last.oz} oz at ${new Date(last.ts * 1000).toLocaleString()} (${last.phase})`
          : 'No dose has been given in this run yet.'
      }));
      container.appendChild(card);
    });
  }

  async function saveSchedule(name, patch) {
    const dosing = JSON.parse(JSON.stringify(Util.get(state.config, 'dosing', {})));
    dosing.schedules = dosing.schedules || {};
    dosing.schedules[name] = Object.assign({}, dosing.schedules[name], patch);
    try {
      state.config = await Api.replaceSection('dosing', dosing);
      applyConfigToFields();
      renderConfigDerived();
      toast('Schedule saved', 'ok');
    } catch (error) {
      toast(error.message, 'error');
    }
  }

  function renderPhChart() {
    const cutoff = Util.get(state.config, 'ph_control.waste_cutoff_ph', 5.5);
    Charts.panels($('#chart-ph-cutoff'), {
      points: state.points,
      panels: [
        { label: `pH — cutoff ${cutoff}`, height: 120,
          series: [{ key: 'ph', label: 'pH', color: SERIES.ph, digits: 3, fill: true }] },
        { label: 'WASTE PUMP (off / on)', height: 54, min: 0, max: 1,
          series: [{ key: 'pump_waste', label: 'Waste pump', color: 'var(--series-2)',
            digits: 0, type: 'step', fill: true }] }
      ]
    });
  }

  /* ------------------------------------------------------------- status */
  function renderStatusPage() {
    const status = state.status;
    if (!status) return;
    const summary = $('#status-summary');
    summary.innerHTML = '';
    const ok = (status.alarms || []).length === 0 && !status.estop;
    [['Overall', status.estop ? 'STOPPED' : ok ? 'NOMINAL' : 'ATTENTION', '',
      `${status.alarms.length} active alarm(s)`],
     ['Mode', status.mode.toUpperCase(), '',
      status.mode === 'auto' ? 'engine is driving' : 'operator is driving'],
     ['Uptime', Util.duration(status.uptime_s), '',
      `${status.loop.count.toLocaleString()} control cycles`],
     ['Backend', status.backend.simulated ? 'SIM' : 'LIVE', '',
      `${status.backend.name} · ${status.backend.platform}`]
    ].forEach(([label, value, unit, meta]) => {
      summary.appendChild(tile(label, value, unit, meta));
    });
    $('#status-stamp').textContent = `updated ${Util.stamp(status.ts)}`;

    const table = $('#status-table');
    table.innerHTML = '';
    table.appendChild(Util.el('thead', {}, [Util.el('tr', {}, [
      'Component', 'State', 'Output', 'Wiring', 'Runtime', 'Cycles', 'Commanded by', 'Health'
    ].map((text) => Util.el('th', { text })))]));
    const body = Util.el('tbody');
    Object.entries(status.devices).forEach(([key, device]) => {
      let output = '—';
      let wiring = '—';
      if (device.kind === 'peltier') {
        output = `${device.duty_percent} % ${device.direction || 'off'} (${device.governor.state})`;
        wiring = `PWM ${device.pwm_side || '—'}, cap ${device.max_duty_percent} %`;
      } else if (device.kind === 'pump') {
        output = device.on ? `ON ${device.on_for_s.toFixed(0)} s / ${device.max_run_s} s` : 'off';
        wiring = `PCA ch ${device.channel} · ${device.flow_oz_per_min} oz/min`;
      } else if (device.kind === 'light' || device.kind === 'fans') {
        output = `${device.percent} %`;
        wiring = device.kind === 'fans' ? `PCA ch ${device.channels.join(' + ')}` : `PCA ch ${device.channel}`;
      } else {
        output = device.on ? `ON ${Util.duration(device.on_for_s)}` : 'off';
        wiring = `GPIO ${device.pin}${device.active_high ? '' : ' (active low)'}`;
      }
      const level = device.fault ? 'critical' : device.last_error ? 'warning'
        : (device.on || device.percent > 0 || device.duty_percent > 0) ? 'good' : null;
      body.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: device.label }),
        Util.el('td', {}, [Util.el('span', { class: 'pill', 'data-level': level || '' }, [
          Util.el('span', { class: 'dot' }),
          Util.el('span', { text: device.fault ? 'FAULT' : (device.on || device.percent > 0 || device.duty_percent > 0) ? 'active' : 'idle' })
        ])]),
        Util.el('td', { class: 'mono', text: output }),
        Util.el('td', { class: 'mono dim', text: wiring }),
        Util.el('td', { class: 'num', text: Util.duration(device.runtime_total_s) }),
        Util.el('td', { class: 'num', text: device.cycles }),
        Util.el('td', { class: 'mono dim', text: device.source }),
        Util.el('td', { class: 'mono', text: device.fault || device.last_error || 'ok' })
      ]));
    });
    table.appendChild(body);

    const sensorTable = $('#status-sensors');
    sensorTable.innerHTML = '';
    sensorTable.appendChild(Util.el('thead', {}, [Util.el('tr', {},
      ['Sensor / bus', 'State', 'Reading', 'Last good', 'Detail']
        .map((text) => Util.el('th', { text })))]));
    const sensorBody = Util.el('tbody');
    const frame = status.sensors.frame;
    const readings = {
      sht40: `${Util.fmt(frame.temp_sht_c, 2)} °C · ${Util.fmt(frame.humidity_pct, 1)} %`,
      bmp388: `${Util.fmt(frame.pressure_hpa, 2)} hPa · ${Util.fmt(frame.temp_bmp_c, 2)} °C`,
      ph: `${Util.fmt(frame.ph, 3)} pH · ${Util.fmt(frame.ph_volts, 4)} V`
    };
    Object.entries(status.sensors.sensors).forEach(([name, entry]) => {
      sensorBody.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: name }),
        Util.el('td', {}, [Util.el('span', { class: 'pill', 'data-level': entry.ok ? 'good' : 'serious' }, [
          Util.el('span', { class: 'dot' }), Util.el('span', { text: entry.ok ? 'ok' : 'fail' })
        ])]),
        Util.el('td', { class: 'mono', text: readings[name] || (frame.heatsink[name.split(':')[1]] !== undefined
          ? `${Util.fmt(frame.heatsink[name.split(':')[1]], 2)} °C` : '—') }),
        Util.el('td', { class: 'mono dim', text: entry.last_ok_ts ? Util.clock(entry.last_ok_ts) : 'never' }),
        Util.el('td', { class: 'mono wrap', text: entry.error || `${entry.fails} failures` })
      ]));
    });
    Object.entries(status.health).forEach(([name, entry]) => {
      sensorBody.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: name }),
        Util.el('td', {}, [Util.el('span', { class: 'pill', 'data-level': entry.ok ? 'good' : 'serious' }, [
          Util.el('span', { class: 'dot' }), Util.el('span', { text: entry.ok ? 'ok' : 'fail' })
        ])]),
        Util.el('td', { class: 'dim', text: entry.simulated ? 'simulated' : 'hardware' }),
        Util.el('td', { text: '—' }),
        Util.el('td', { class: 'mono', text: entry.error || 'ok' })
      ]));
    });
    const python = status.backend.python;
    if (python) {
      sensorBody.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: 'python' }),
        Util.el('td', {}, [Util.el('span', { class: 'pill' }, [
          Util.el('span', { class: 'dot' }), Util.el('span', { text: 'running' })
        ])]),
        Util.el('td', { class: 'mono', text: '—' }),
        Util.el('td', { class: 'mono dim', text: '—' }),
        Util.el('td', { class: 'mono wrap', text: python })
      ]));
    }
    sensorTable.appendChild(sensorBody);

    const alarms = $('#status-alarms');
    alarms.innerHTML = '';
    if (!(status.alarms || []).length) {
      alarms.appendChild(Util.el('div', { class: 'notice', 'data-level': 'info',
        text: 'No alarms. Every sensor is reading and no component is faulted.' }));
    }
    (status.alarms || []).forEach((alarm) => {
      alarms.appendChild(Util.el('div', { class: 'notice', 'data-level': alarm.level }, [
        Util.el('time', { text: alarm.level }),
        Util.el('span', { text: alarm.message })
      ]));
    });
  }

  async function loadEvents() {
    try {
      const data = await Api.events(150);
      const table = $('#status-events');
      table.innerHTML = '';
      table.appendChild(Util.el('thead', {}, [Util.el('tr', {},
        ['Time', 'Component', 'Action', 'Detail'].map((text) => Util.el('th', { text })))]));
      const body = Util.el('tbody');
      (data.events || []).forEach((event) => {
        body.appendChild(Util.el('tr', {}, [
          Util.el('td', { class: 'mono dim', text: Util.clock(event.ts) }),
          Util.el('td', { text: event.device }),
          Util.el('td', { class: 'mono', text: event.action }),
          Util.el('td', { class: 'mono dim', text: JSON.stringify(event.detail) })
        ]));
      });
      table.appendChild(body);
    } catch (error) { /* ignore */ }
  }

  /* ------------------------------------------------------------- manual */
  function renderManual() {
    const status = state.status;
    if (!status) return;
    // Rebuilding this page replaces every control, so never do it while the
    // operator has one of them in hand.
    if (holdsFocus($('#page-manual'))) return;
    const pill = $('#manual-mode');
    pill.setAttribute('data-level', status.mode === 'manual' ? 'warning' : 'accent');
    pill.lastElementChild.textContent = status.mode === 'manual'
      ? 'MANUAL — you drive' : 'AUTO — engine drives';
    $('#btn-mode-auto').setAttribute('aria-pressed', String(status.mode === 'auto'));
    $('#btn-mode-manual').setAttribute('aria-pressed', String(status.mode === 'manual'));

    const peltier = status.devices.peltier;
    $('#pelt-percent').max = peltier.max_duty_percent;
    const gov = $('#pelt-gov');
    const level = { idle: 'good', stage1: 'warning', stage2: 'warning', cooldown: 'serious' };
    gov.setAttribute('data-level', level[peltier.governor.state] || '');
    gov.lastElementChild.textContent = peltier.governor.state === 'cooldown'
      ? `cooldown ${peltier.governor.cooldown_remaining_s.toFixed(0)} s`
      : `${peltier.governor.state} · ≤ ${peltier.governor.allowed_percent} %`;

    const info = $('#pelt-info');
    info.innerHTML = '';
    [['Output', `${peltier.duty_percent} % ${peltier.direction || 'off'}`],
     ['Commanded', `${peltier.command_percent} % ${peltier.command_direction || '—'}`],
     ['Approx. voltage', `${peltier.approx_volts} V`],
     ['Stage time left', Util.duration(peltier.governor.stage_remaining_s)],
     ['Direction dwell', Util.duration(peltier.dwell_remaining_s)],
     ['Heatsinks', Object.entries(peltier.heatsink_temps).map(([k, v]) => `${k}: ${Util.fmt(v, 1)} °C`).join(', ') || 'none configured'],
     ['Fault', peltier.fault || 'none'],
     ['Governor note', peltier.governor.reason || '—']
    ].forEach(([k, v]) => {
      info.appendChild(Util.el('dt', { text: k }));
      info.appendChild(Util.el('dd', { text: String(v) }));
    });
    Charts.governor($('#chart-governor'), peltier.governor.profile, peltier.governor);

    const modules = $('#pelt-modules');
    modules.innerHTML = '';
    peltier.modules.forEach((module) => {
      modules.appendChild(Util.el('button', {
        class: 'btn small',
        'aria-pressed': String(module.enabled),
        text: `Module ${module.number}: ${module.enabled ? 'enabled' : 'disabled'}` +
          (module.driver_on ? ' · driver ON' : ''),
        onclick: () => act(Api.command('peltier', 'module',
          { number: module.number, enabled: !module.enabled }),
          `Module ${module.number} ${module.enabled ? 'disabled' : 'enabled'}`)
      }));
    });

    // pumps
    const pumpBox = $('#pump-controls');
    pumpBox.innerHTML = '';
    ['initial', 'reuse', 'waste'].forEach((name) => {
      const device = status.devices[`pump_${name}`];
      const seconds = transientInput(`pump.${name}.seconds`, 10,
                                     { min: 1, step: 1, class: 'w-xs' });
      const ounces = transientInput(`pump.${name}.ounces`, 1,
                                    { min: 0.1, step: 0.1, class: 'w-xs' });
      pumpBox.appendChild(Util.el('div', { class: 'device-row' }, [
        Util.el('div', { class: 'name' }, [
          Util.el('span', { text: device.label }),
          Util.el('small', { text: `ch ${device.channel} · ${device.flow_oz_per_min} oz/min · limit ${device.max_run_s} s` })
        ]),
        Util.el('div', { class: 'btn-group controls' }, [
          seconds, Util.el('span', { class: 'hint', text: 's' }),
          Util.el('button', { class: 'btn small', text: 'Run',
            onclick: () => act(Api.command(`pump_${name}`, 'on', { seconds: Number(seconds.value) }),
              `${name} pump running`) }),
          ounces, Util.el('span', { class: 'hint', text: 'oz' }),
          Util.el('button', { class: 'btn small', text: 'Dose',
            onclick: () => act(Api.command(`pump_${name}`, 'dispense', { ounces: Number(ounces.value) }),
              `${name} pump dosing ${ounces.value} oz`) }),
          Util.el('button', { class: 'btn small', text: 'Hold on',
            onclick: () => act(Api.command(`pump_${name}`, 'on', {}), `${name} pump on`) })
        ]),
        Util.el('div', { class: 'btn-group state' }, [
          Util.el('span', { class: 'pill', 'data-level': device.on ? 'good' : '' }, [
            Util.el('span', { class: 'dot' }),
            Util.el('span', { text: device.on
              ? `${device.on_for_s.toFixed(0)} s · ${device.dispensing_oz.toFixed(2)} oz` : 'off' })
          ]),
          Util.el('button', { class: 'btn small danger', text: 'Stop',
            onclick: () => act(Api.command(`pump_${name}`, 'off', {}), `${name} pump stopped`) })
        ])
      ]));
    });

    // switches
    const switchBox = $('#switch-controls');
    switchBox.innerHTML = '';
    ['humidifier', 'peltier_fan', 'oxygen_fan'].forEach((key) => {
      const device = status.devices[key];
      const seconds = transientInput(`switch.${key}.seconds`, 30,
                                     { min: 1, step: 5, class: 'w-xs' });
      switchBox.appendChild(Util.el('div', { class: 'device-row' }, [
        Util.el('div', { class: 'name' }, [
          Util.el('span', { text: device.label }),
          Util.el('small', { text: `GPIO ${device.pin}${device.max_on_s ? ` · limit ${device.max_on_s} s` : ''}` })
        ]),
        Util.el('div', { class: 'btn-group controls' }, [
          Util.el('button', { class: 'btn small', text: 'On',
            onclick: () => act(Api.command(key, 'on', {}), `${device.label} on`) }),
          seconds, Util.el('span', { class: 'hint', text: 's' }),
          Util.el('button', { class: 'btn small', text: 'Timed run',
            onclick: () => act(Api.command(key, 'on', { seconds: Number(seconds.value) }),
              `${device.label} on for ${seconds.value} s`) }),
          Util.el('button', { class: 'btn small danger', text: 'Off',
            onclick: () => act(Api.command(key, 'off', {}), `${device.label} off`) })
        ]),
        Util.el('div', { class: 'btn-group state' }, [
          Util.el('span', { class: 'pill', 'data-level': device.on ? 'good' : '' }, [
            Util.el('span', { class: 'dot' }),
            Util.el('span', { text: device.on
              ? `on ${Util.duration(device.on_for_s)}${device.stops_in_s ? ` · stops in ${device.stops_in_s.toFixed(0)} s` : ''}`
              : `off ${Util.duration(device.off_for_s)}` })
          ])
        ])
      ]));
    });

    const light = status.devices.light;
    const lightInfo = $('#light-info');
    lightInfo.innerHTML = '';
    [['Brightness', `${light.percent} %`], ['Channel', light.channel],
     ['Fading to', light.fading_to === null ? '—' : `${light.fading_to} %`],
     ['Commanded by', light.source]].forEach(([k, v]) => {
      lightInfo.appendChild(Util.el('dt', { text: k }));
      lightInfo.appendChild(Util.el('dd', { text: String(v) }));
    });
    $('#fan-chan').textContent = `ch ${status.devices.circulation_fans.channels.join(' + ')}`;
  }

  function renderManualLive() {
    if (!state.live || !state.live.devices) return;
    const devices = state.live.devices;
    if (document.activeElement !== $('#light-percent')) {
      $('#light-percent').value = Math.round(devices.light.percent);
      $('#light-percent-out').textContent = `${Math.round(devices.light.percent)} %`;
    }
    if (document.activeElement !== $('#fan-percent')) {
      $('#fan-percent').value = Math.round(devices.circulation_fans.percent);
      $('#fan-percent-out').textContent = `${Math.round(devices.circulation_fans.percent)} %`;
    }
  }

  /* ------------------------------------------------------------ sensors */
  function renderSensors() {
    const status = state.status;
    if (!status) return;
    const frame = status.sensors.frame;
    const table = $('#sensor-readings');
    table.innerHTML = '';
    table.appendChild(Util.el('thead', {}, [Util.el('tr', {},
      ['Measurement', 'Value', 'Source'].map((text) => Util.el('th', { text })))]));
    const body = Util.el('tbody');
    [['Reactor temperature', Util.fmt(frame.temp_c, 3, '°C'), Util.get(state.config, 'sensors.temperature_source', 'average')],
     ['SHT40 temperature', Util.fmt(frame.temp_sht_c, 3, '°C'), 'SHT40'],
     ['BMP388 temperature', Util.fmt(frame.temp_bmp_c, 3, '°C'), 'BMP388'],
     ['Humidity', Util.fmt(frame.humidity_pct, 2, '%'), 'SHT40'],
     ['Dew point', Util.fmt(frame.dew_point_c, 2, '°C'), 'derived'],
     ['Pressure', Util.fmt(frame.pressure_hpa, 3, 'hPa'), 'BMP388'],
     ['Altitude', frame.altitude_m === null ? 'disabled' : Util.fmt(frame.altitude_m, 1, 'm'), 'BMP388'],
     ['pH', Util.fmt(frame.ph, 3), 'SEN0161 / ADS1115'],
     ['pH voltage', Util.fmt(frame.ph_volts, 4, 'V'), 'ADS1115'],
     ['Hottest heatsink', Util.fmt(frame.heatsink_max_c, 2, '°C'), 'DS18B20']
    ].forEach(([label, value, source]) => {
      body.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: label }),
        Util.el('td', { class: 'num', text: value }),
        Util.el('td', { class: 'dim mono', text: source })
      ]));
    });
    Object.entries(frame.heatsink || {}).forEach(([id, value]) => {
      body.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: `Heatsink ${id}` }),
        Util.el('td', { class: 'num', text: Util.fmt(value, 2, '°C') }),
        Util.el('td', { class: 'dim mono', text: 'DS18B20' })
      ]));
    });
    table.appendChild(body);

    const cal = status.sensors.ph_calibration || {};
    const calInfo = $('#ph-cal-info');
    calInfo.innerHTML = '';
    [['Calibration', cal.slope ? 'saved' : 'none — using nominal 3.5 pH/V'],
     ['Slope', cal.slope ? `${cal.slope.toFixed(4)} pH/V` : '—'],
     ['Intercept', cal.intercept !== undefined ? cal.intercept.toFixed(4) : '—'],
     ['Probe efficiency', cal.probe_efficiency_pct ? `${cal.probe_efficiency_pct} %` : '—'],
     ['Worst fit error', cal.max_fit_error_ph !== undefined ? `${cal.max_fit_error_ph} pH` : '—'],
     ['Calibrated at', cal.calibrated_at || '—']
    ].forEach(([k, v]) => {
      calInfo.appendChild(Util.el('dt', { text: k }));
      calInfo.appendChild(Util.el('dd', { text: String(v) }));
    });

    const found = status.sensors.available_ds18b20 || [];
    $('#ds-found').textContent = found.length
      ? `Detected on the 1-Wire bus: ${found.join(', ')}`
      : 'No DS18B20 sensors detected on the 1-Wire bus.';
  }

  function renderAlarmTable() {
    const table = $('#alarm-table');
    if (!table || !state.config) return;
    if (holdsFocus(table)) return;
    table.innerHTML = '';
    table.appendChild(Util.el('thead', {}, [Util.el('tr', {},
      ['Measurement', 'On', 'Low', 'High'].map((text) => Util.el('th', { text })))]));
    const body = Util.el('tbody');
    const labels = {
      temp_c: 'Temperature (°C)', humidity_pct: 'Humidity (%)',
      pressure_hpa: 'Pressure (hPa)', ph: 'pH', heatsink_c: 'Heatsink (°C)'
    };
    Object.entries(Util.get(state.config, 'sensors.alarms', {})).forEach(([key, rule]) => {
      const make = (field, step) => {
        const input = Util.el('input', { type: 'number', step, value: rule[field], class: 'w-sm' });
        input.addEventListener('change', async () => {
          state.config = await Api.patchConfig(
            Util.patchFor(`sensors.alarms.${key}.${field}`, Number(input.value)));
        });
        return input;
      };
      const toggle = Util.el('input', { type: 'checkbox' });
      toggle.checked = rule.enabled !== false;
      toggle.addEventListener('change', async () => {
        state.config = await Api.patchConfig(
          Util.patchFor(`sensors.alarms.${key}.enabled`, toggle.checked));
      });
      body.appendChild(Util.el('tr', {}, [
        Util.el('td', { text: labels[key] || key }),
        Util.el('td', { class: 'tight' }, [toggle]),
        Util.el('td', {}, [make('low', '0.1')]),
        Util.el('td', {}, [make('high', '0.1')])
      ]));
    });
    table.appendChild(body);
  }

  function renderCalPoints() {
    const container = $('#cal-points');
    if (!container) return;
    if (holdsFocus(container)) return;
    container.innerHTML = '';
    state.calPoints.forEach((point, index) => {
      const ph = Util.el('input', { type: 'number', step: '0.01', value: point.ph, class: 'w-xs' });
      ph.addEventListener('change', () => { point.ph = Number(ph.value); });
      const volts = Util.el('input', {
        type: 'number', step: '0.0001', value: point.volts === null ? '' : point.volts,
        placeholder: 'volts', class: 'w-md'
      });
      volts.addEventListener('change', () => {
        point.volts = volts.value === '' ? null : Number(volts.value);
      });
      container.appendChild(Util.el('div', { class: 'cal-row' }, [
        Util.el('span', { class: 'hint', text: `Buffer ${index + 1}` }), ph,
        Util.el('span', { class: 'hint', text: 'pH  =' }), volts,
        Util.el('button', {
          class: 'btn small', text: 'Capture',
          onclick: async () => {
            try {
              const reading = await Api.readPh(40);
              point.volts = Number(reading.volts.toFixed(5));
              volts.value = point.volts;
              toast(`Captured ${point.volts} V (spread ${(reading.spread_v * 1000).toFixed(1)} mV)`, 'ok');
            } catch (error) { toast(error.message, 'error'); }
          }
        }),
        Util.el('button', {
          class: 'btn small danger', text: '✕',
          onclick: () => {
            state.calPoints.splice(index, 1);
            renderCalPoints();
          }
        })
      ]));
    });
  }

  /* --------------------------------------------------------------- logs */
  async function loadLogs() {
    try {
      const data = await Api.logs();
      const status = data.status;
      const info = $('#logs-status');
      info.innerHTML = '';
      [['Recording', status.enabled ? 'yes' : 'paused'],
       ['Interval', Util.duration(status.interval_s)],
       ['Rotation', status.rotation],
       ['Current file', status.current_file || '—'],
       ['Samples in file', status.samples_in_file],
       ['Written this session', status.samples_written],
       ['Last error', status.last_error || 'none']
      ].forEach(([k, v]) => {
        info.appendChild(Util.el('dt', { text: k }));
        info.appendChild(Util.el('dd', { text: String(v) }));
      });
      $('#logs-dir').textContent = `Files are written to ${status.log_dir}`;

      const table = $('#logs-table');
      table.innerHTML = '';
      table.appendChild(Util.el('thead', {}, [Util.el('tr', {},
        ['File', 'Size', 'Last written', '', ''].map((text) => Util.el('th', { text })))]));
      const body = Util.el('tbody');
      (data.files || []).forEach((file) => {
        body.appendChild(Util.el('tr', {}, [
          Util.el('td', { class: 'mono', text: file.name + (file.active ? '  ← active' : '') }),
          Util.el('td', { class: 'num', text: `${(file.bytes / 1024).toFixed(1)} kB` }),
          Util.el('td', { class: 'mono dim', text: file.modified.replace('T', ' ') }),
          Util.el('td', {}, [Util.el('a', { class: 'btn small', href: `/download/${encodeURIComponent(file.name)}`,
            text: 'Download' })]),
          Util.el('td', {}, [Util.el('a', { class: 'btn small', href: `/download/${encodeURIComponent(file.name)}`,
            target: '_blank', text: 'Open' })])
        ]));
      });
      table.appendChild(body);

      if (state.live) {
        const preview = JSON.parse(JSON.stringify(state.live));
        delete preview.devices;
        delete preview.alarms;
        delete preview.logging;
        $('#sample-preview').textContent = JSON.stringify(preview, null, 2);
      }
    } catch (error) { toast(error.message, 'error'); }
  }

  /* ----------------------------------------------------------- bindings */
  function wire() {
    $$('#tabs button').forEach((button) =>
      button.addEventListener('click', () => showPage(button.dataset.page)));

    $('#btn-estop').addEventListener('click', () =>
      act(Api.estop('dashboard button'), 'Emergency stop engaged'));
    $('#side-health').addEventListener('click', showAlarms);

    $$('[data-goto]').forEach((button) => {
      button.addEventListener('click', () => showPage(button.dataset.goto));
    });

    $('#btn-gov-reset').addEventListener('click', async () => {
      const ok = await confirmDialog({
        title: 'Restore the recommended duty profile',
        body: 'The governor goes back to the figures the reactor was commissioned with.',
        points: ['75 % for 10 s', 'then 50 % for 20 s', 'then off for 5 minutes'],
        confirmLabel: 'Restore it', danger: false
      });
      if (!ok) return;
      try {
        await Api.resetDutyProfile();
        state.config = await Api.getConfig();
        applyConfigToFields();
        renderConfigDerived();
        toast('Duty profile restored', 'ok');
      } catch (error) { toast(error.message, 'error'); }
    });

    // ---- cycle ----
    const startCycle = async (fresh) => {
      if (fresh) {
        const ok = await confirmDialog({
          title: 'Start a new cycle',
          body: 'The engine takes over every component and the run clock restarts at day 0.',
          points: ['Dose history and the day counter are cleared',
                   'Set points, schedules and the pH cutoff are applied as configured',
                   'You can still take any component over from the Manual control page'],
          confirmLabel: 'Start the cycle', danger: false
        });
        if (!ok) return;
      }
      await act(Api.startCycle(fresh), fresh ? 'Cycle started at day 0' : 'Cycle resumed');
    };
    const stopCycle = async () => {
      const ok = await confirmDialog({
        title: 'Stop the cycle',
        body: 'Every engine-driven output switches off. The run clock is kept, '
            + 'so you can resume this run later.',
        confirmLabel: 'Stop the cycle'
      });
      if (ok) await act(Api.stopCycle('operator request'), 'Cycle stopped');
    };
    $('#btn-cycle').addEventListener('click', () => {
      const on = state.status && state.status.cycle && state.status.cycle.active;
      return on ? stopCycle() : startCycle(!(state.status && state.status.run.started_at));
    });
    $('#btn-cycle-start2').addEventListener('click', () => startCycle(true));
    $('#btn-cycle-resume').addEventListener('click', () => startCycle(false));
    $('#btn-cycle-stop').addEventListener('click', stopCycle);

    // ---- exit ----
    $('#btn-exit').addEventListener('click', async () => {
      const status = state.status;
      const points = ['Every output is driven off — Peltier, pumps, light, fans, humidifier'];
      if (status && status.cycle && status.cycle.active) {
        points.push('The cycle is stopped; the run clock is kept for when you start again');
      }
      points.push('Recorded data and your settings are saved on disk');
      points.push('The reactor is left unattended until you start the application again');
      const ok = await confirmDialog({
        title: 'Exit the application',
        body: 'This shuts down the control engine and closes the dashboard.',
        points, confirmLabel: 'Shut down'
      });
      if (!ok) return;
      try {
        await Api.shutdown('dashboard exit button');
        showShutdownScreen();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
    $('#btn-estop-clear').addEventListener('click', () =>
      act(Api.clearEstop(), 'Emergency stop cleared'));
    $('#btn-all-off').addEventListener('click', () =>
      act(Api.allOff('manual all-off'), 'All outputs off'));
    $('#btn-mode-auto').addEventListener('click', () => act(Api.setMode('auto'), 'AUTO mode'));
    $('#btn-mode-manual').addEventListener('click', () => act(Api.setMode('manual'), 'MANUAL mode'));

    // logging controls
    $('#log-enabled').addEventListener('change', (event) =>
      Api.patchConfig({ logging: { enabled: event.target.checked } }).then(refreshConfig));
    $('#log-rotation').addEventListener('change', (event) =>
      Api.patchConfig({ logging: { file_rotation: event.target.value } }).then(refreshConfig));
    const pushInterval = () => {
      const unit = Number($('#log-interval-unit').value) || 1;
      const seconds = Math.max(0.2, Number($('#log-interval').value) * unit);
      Api.patchConfig({ logging: { interval_s: seconds } })
        .then(() => { toast(`Logging every ${Util.duration(seconds)}`, 'ok'); refreshConfig(); })
        .catch((error) => toast(error.message, 'error'));
    };
    $('#log-interval').addEventListener('change', pushInterval);
    $('#log-interval-unit').addEventListener('change', pushInterval);
    $$('[data-log-preset]').forEach((button) => button.addEventListener('click', () => {
      $('#log-interval-unit').value = '1';
      $('#log-interval').value = button.dataset.logPreset;
      pushInterval();
    }));
    $('#btn-log-sample').addEventListener('click', () =>
      act(Api.writeSample(), 'Sample written'));
    $('#btn-log-rotate').addEventListener('click', () =>
      act(Api.rotateLog(), 'A new log file will be started'));
    $('#btn-logs-refresh').addEventListener('click', loadLogs);
    $('#btn-logs-prune').addEventListener('click', async () => {
      const data = await act(Api.pruneLogs());
      toast(`${(data.removed || []).length} file(s) removed`, 'ok');
      loadLogs();
    });

    $('#chart-window').addEventListener('change', (event) => {
      state.windowMinutes = Number(event.target.value);
      Api.patchConfig({ ui: { chart_window_minutes: state.windowMinutes } });
      refreshSeries();
    });

    $('#btn-run-start').addEventListener('click', async () => {
      const ok = await confirmDialog({
        title: 'Start a new run',
        body: 'The day counter restarts at 0 and the dose history for this run is cleared.',
        confirmLabel: 'Start a new run', danger: false
      });
      if (ok) act(Api.startRun(), 'Run started — day 0');
    });
    $('#btn-run-reset').addEventListener('click', async () => {
      const ok = await confirmDialog({
        title: 'Clear the run clock',
        body: 'The cycle stops, every output goes off and the run history is cleared. '
            + 'Dosing schedules cannot run again until a new run is started.',
        confirmLabel: 'Clear the run'
      });
      if (ok) act(Api.resetRun(), 'Run clock cleared');
    });

    // peltier
    const peltSlider = $('#pelt-percent');
    peltSlider.addEventListener('input', () => {
      $('#pelt-percent-out').textContent = `${peltSlider.value} %`;
    });
    $('#btn-pelt-cold').addEventListener('click', () =>
      act(Api.command('peltier', 'set', { direction: 'cold', percent: Number(peltSlider.value) }),
        `Cooling at ${peltSlider.value} %`));
    $('#btn-pelt-hot').addEventListener('click', () =>
      act(Api.command('peltier', 'set', { direction: 'hot', percent: Number(peltSlider.value) }),
        `Heating at ${peltSlider.value} %`));
    $('#btn-pelt-off').addEventListener('click', () =>
      act(Api.command('peltier', 'off', {}), 'Peltier off'));
    $('#btn-pelt-stop').addEventListener('click', () =>
      act(Api.command('peltier', 'stop', { reason: 'manual latch stop' }), 'Peltier latched off'));
    $('#btn-pelt-reset').addEventListener('click', () =>
      act(Api.command('peltier', 'reset_fault', {}), 'Fault cleared'));

    // light & fans
    const lightSlider = $('#light-percent');
    lightSlider.addEventListener('input', () => {
      $('#light-percent-out').textContent = `${lightSlider.value} %`;
    });
    lightSlider.addEventListener('change', () =>
      act(Api.command('light', 'set', { percent: Number(lightSlider.value) })));
    $$('[data-light]').forEach((button) => button.addEventListener('click', () =>
      act(Api.command('light', 'set', { percent: Number(button.dataset.light) }),
        `Light ${button.dataset.light} %`)));
    $('#btn-light-fade').addEventListener('click', () =>
      act(Api.command('light', 'fade', {
        percent: Number(lightSlider.value), seconds: Number($('#light-fade-s').value)
      }), `Fading to ${lightSlider.value} %`));

    const fanSlider = $('#fan-percent');
    fanSlider.addEventListener('input', () => {
      $('#fan-percent-out').textContent = `${fanSlider.value} %`;
    });
    fanSlider.addEventListener('change', () =>
      act(Api.command('circulation_fans', 'set', { percent: Number(fanSlider.value) })));
    $$('[data-fan]').forEach((button) => button.addEventListener('click', () =>
      act(Api.command('circulation_fans', 'set', { percent: Number(button.dataset.fan) }),
        `Fans ${button.dataset.fan} %`)));

    // sensors
    $('#btn-sensor-read').addEventListener('click', async () => {
      await Api.readSensors();
      await refreshStatus();
      toast('Sensors read', 'ok');
    });
    $('#btn-cal-add').addEventListener('click', () => {
      state.calPoints.push({ ph: 10.0, volts: null });
      renderCalPoints();
    });
    $('#btn-cal-save').addEventListener('click', async () => {
      const points = state.calPoints.filter((p) => p.volts !== null && p.volts !== undefined);
      if (points.length < 2) { toast('Capture at least two buffer points first', 'error'); return; }
      try {
        const result = await Api.calibratePh(points);
        toast(`Saved: ${result.slope.toFixed(3)} pH/V, probe ${result.probe_efficiency_pct} %`, 'ok');
        refreshStatus();
      } catch (error) { toast(error.message, 'error'); }
    });
    $('#btn-cal-clear').addEventListener('click', () =>
      act(Api.clearPhCalibration(), 'Calibration deleted'));

    const pushIds = async () => {
      const parse = (text) => text.split(/[,\s]+/).map((s) => s.trim()).filter(Boolean);
      state.config = await Api.patchConfig({
        sensors: { ds18b20: {
          module1_ids: parse($('#ds-mod1').value),
          module2_ids: parse($('#ds-mod2').value)
        } }
      });
      toast('Heatsink sensor IDs saved', 'ok');
    };
    $('#ds-mod1').addEventListener('change', pushIds);
    $('#ds-mod2').addEventListener('change', pushIds);

    $('#btn-events-refresh').addEventListener('click', loadEvents);

    let resizeTimer = null;
    window.addEventListener('resize', () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(render, 150);     // charts are sized in pixels
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && event.shiftKey) {
        Api.estop('shift+escape').then(refreshStatus);
      }
      if (event.key === 'F11') return;    // let the browser handle fullscreen
    });
  }

  function render() {
    renderHeader();
    if (state.page === 'dashboard') { renderTiles(); renderCharts(); renderDashboardSide(); }
    if (state.page === 'status') renderStatusPage();
    if (state.page === 'manual') { renderManual(); renderManualLive(); }
    if (state.page === 'sensors') renderSensors();
    if (state.page === 'schedules') { renderScheduleCards(); renderPhChart(); }
  }

  /* --------------------------------------------------------------- boot */
  async function boot() {
    wire();
    bindConfigFields();
    await refreshConfig();
    state.windowMinutes = Util.get(state.config, 'ui.chart_window_minutes', 30);
    $('#chart-window').value = String(state.windowMinutes);
    await refreshStatus();
    await refreshSeries();
    await refreshLive();
    render();

    const refreshMs = Util.get(state.config, 'ui.refresh_ms', 1000);
    setInterval(refreshLive, refreshMs);
    setInterval(refreshStatus, Math.max(1500, refreshMs * 2));
    setInterval(refreshSeries, Math.max(3000, refreshMs * 4));
    setInterval(() => { if (state.page === 'logs') loadLogs(); }, 10000);
  }

  // boot() is async: an exception in it would otherwise be an unhandled
  // rejection, leaving the whole dashboard stuck on "starting…" with no clue
  // as to why. Say what broke, on the page and in the console.
  document.addEventListener('DOMContentLoaded', () => {
    boot().catch((error) => {
      console.error('TEGRA dashboard failed to start:', error);
      const brand = $('#brand-backend');
      if (brand) brand.textContent = 'start failed';
      const banner = $('#estop-banner');
      if (banner) {
        banner.classList.add('show');
        banner.innerHTML = '';
        banner.appendChild(Util.el('strong', { text: 'DASHBOARD FAILED TO START' }));
        banner.appendChild(Util.el('span', {
          text: `${error && error.message ? error.message : error}`
        }));
        banner.appendChild(Util.el('span', { class: 'spacer' }));
        banner.appendChild(Util.el('button', {
          class: 'btn', text: 'Reload', onclick: () => window.location.reload()
        }));
      }
    });
  });
})();
