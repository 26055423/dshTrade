(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const fmt = (value, digits = 2) => {
    if (value === null || value === undefined) return '—';
    const number = Number(value);
    if (!Number.isFinite(number)) return '—';
    return number.toLocaleString('en-US', { maximumFractionDigits: digits });
  };
  const fmtPrice = (value) => fmt(value, 5);
  const fmtVolume = (value) => fmt(value, 4);
  const fmtSigned = (value) => {
    const number = Number(value);
    if (!Number.isFinite(number)) return '—';
    const text = fmt(Math.abs(number), 2);
    return number > 0 ? '+' + text : number < 0 ? '-' + text : text;
  };
  const text = (tag, className, value = '') => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = value;
    return node;
  };
  const show = (node, message) => {
    node.textContent = message || '';
    node.hidden = !message;
  };

  let servers = [];
  let token = '';
  let session = null;
  let busy = false;
  let pollTimer = 0;
  let pairingDeadline = 0;

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (token && !headers.Authorization) headers.Authorization = 'Bearer ' + token;
    const response = await fetch(path, Object.assign({ cache: 'no-store' }, options, { headers }));
    let body = null;
    try { body = await response.json(); } catch { /* non-JSON response */ }
    if (!response.ok || (body && body.ok === false)) {
      const error = new Error((body && body.error) || ('请求失败（' + response.status + '）'));
      error.status = response.status;
      throw error;
    }
    return body;
  }

  function updateServerHint() {
    const selected = servers.find((item) => item.id === $('server').value);
    if (!selected) {
      show($('serverHint'), '没有可用的服务器映射');
      return;
    }
    show($('serverHint'), '后台映射：' + selected.server + ' → ' + selected.address);
  }

  async function loadServers() {
    try {
      const data = await api('/api/servers');
      servers = Array.isArray(data.servers) ? data.servers : [];
      $('server').replaceChildren();
      for (const server of servers) {
        const option = document.createElement('option');
        option.value = server.id;
        option.textContent = server.label + '（' + server.server + '）';
        $('server').append(option);
      }
      if (!servers.length) {
        show($('formError'), '服务器映射为空，请先配置 native_servers.json');
        return;
      }
      updateServerHint();
    } catch (error) {
      show($('formError'), error instanceof Error ? error.message : String(error));
    }
  }

  function stat(label, value) {
    const box = text('div', 'stat');
    box.append(text('span', '', label), text('b', '', value));
    return box;
  }

  function renderTable(container, columns, rows, emptyText) {
    container.replaceChildren();
    if (!rows || !rows.length) {
      container.append(text('div', 'empty', emptyText));
      return;
    }
    const table = document.createElement('table');
    const head = document.createElement('thead');
    const headRow = document.createElement('tr');
    for (const column of columns) headRow.append(text('th', '', column.label));
    head.append(headRow);
    const body = document.createElement('tbody');
    for (const row of rows) {
      const line = document.createElement('tr');
      for (const column of columns) {
        line.append(text('td', column.className ? column.className(row) : '', column.value(row)));
      }
      body.append(line);
    }
    table.append(head, body);
    container.append(table);
  }

  function updatePairingCountdown() {
    const node = $('pairingCountdown');
    if (!pairingDeadline) {
      node.textContent = '';
      return;
    }
    const seconds = Math.max(0, Math.ceil((pairingDeadline - Date.now()) / 1000));
    node.textContent = seconds > 0 ? '剩余 ' + seconds + ' 秒' : '已过期';
    if (seconds <= 0) {
      pairingDeadline = 0;
      if (token) void refreshState();
    }
  }

  function renderPairing(pairing) {
    const card = $('pairingCard');
    if (!pairing || pairing.state === 'none') {
      card.hidden = true;
      pairingDeadline = 0;
      show($('pairingHint'), '');
      $('pairingCode').textContent = '';
      $('pairingCountdown').textContent = '';
      return;
    }
    card.hidden = false;
    const paired = pairing.paired === true || pairing.state === 'paired';
    if (paired) {
      pairingDeadline = 0;
      $('pairingBadge').textContent = '图表已连接';
      show($('pairingHint'), '图表已与本次登录会话配对。关闭图表、重新登录或断开本页都会撤销授权。');
      $('pairingCodeWrap').hidden = true;
      return;
    }
    const locked = pairing.state === 'locked';
    $('pairingBadge').textContent = locked ? '已锁定' : '等待配对';
    show($('pairingHint'), locked
      ? '尝试次数已用完，请等待配对码过期后自动生成新码。'
      : '在本地交易台“连接 MT5”里输入下面的 8 位配对码。');
    $('pairingCodeWrap').hidden = false;
    $('pairingCode').textContent = locked ? '········' : String(pairing.code || '');
    pairingDeadline = Number(pairing.expires_at_ms) || 0;
    updatePairingCountdown();
  }

  function renderSession(current) {
    if (!current) return;
    const account = current.account || {};
    $('sessionTitle').textContent = current.connected ? '已连接券商账号' : '券商连接异常';
    $('sessionMeta').textContent = current.label + ' · ' + current.server + ' · ' + current.address;
    show($('sessionError'), current.error || '');
    renderPairing(current.pairing);
    $('summary').replaceChildren(
      stat('账号', account.login || '—'),
      stat('服务器', current.server || '—'),
      stat('账户只读标记', account.read_only ? '是' : '否'),
      stat('余额', fmt(account.balance, 2)),
      stat('信用', fmt(account.credit, 2)),
      stat('杠杆', account.leverage ? '1:' + account.leverage : '—'),
      stat('品种', String(current.symbols ?? '—')),
      stat('持仓', String((current.positions || []).length)),
      stat('挂单', String((current.orders || []).length)),
    );

    renderTable($('positions'), [
      { label: '票号', value: (row) => row.ticket },
      { label: '品种', value: (row) => row.symbol || '—' },
      { label: '方向', value: (row) => (row.side === 'buy' ? '买入' : '卖出') },
      { label: '手数', value: (row) => fmtVolume(row.volume) },
      { label: '开仓价', value: (row) => fmtPrice(row.price_open) },
      { label: '现价', value: (row) => fmtPrice(row.price) },
      { label: '止损', value: (row) => fmtPrice(row.sl) },
      { label: '止盈', value: (row) => fmtPrice(row.tp) },
      {
        label: '浮动盈亏',
        className: (row) => (Number(row.profit) > 0 ? 'up' : Number(row.profit) < 0 ? 'down' : ''),
        value: (row) => fmtSigned(row.profit),
      },
    ], current.positions || [], '暂无持仓');

    renderTable($('orders'), [
      { label: '票号', value: (row) => row.ticket },
      { label: '品种', value: (row) => row.symbol || '—' },
      { label: '类型', value: (row) => row.type },
      { label: '手数', value: (row) => fmtVolume(row.volume) },
      { label: '委托价', value: (row) => fmtPrice(row.price) },
      { label: '止损', value: (row) => fmtPrice(row.sl) },
      { label: '止盈', value: (row) => fmtPrice(row.tp) },
      { label: '注释', value: (row) => row.comment || '—' },
    ], current.orders || [], '暂无挂单');
  }

  function stopPolling() {
    if (pollTimer) window.clearInterval(pollTimer);
    pollTimer = 0;
  }

  function startPolling() {
    stopPolling();
    pollTimer = window.setInterval(() => {
      if (!document.hidden) void refreshState();
    }, 2000);
  }

  async function refreshState(manual = false) {
    if (!token) return;
    try {
      const data = await api('/api/state');
      session = data.session;
      renderSession(session);
      if (manual) show($('sessionStatus'), '已刷新 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false }));
      else show($('sessionStatus'), '');
    } catch (error) {
      if (error && error.status === 401) {
        returnToLogin('登录会话已过期，请重新连接。');
        return;
      }
      show($('sessionError'), error instanceof Error ? error.message : String(error));
    }
  }

  function returnToLogin(message = '') {
    stopPolling();
    token = '';
    session = null;
    pairingDeadline = 0;
    $('accountCard').hidden = true;
    $('loginCard').hidden = false;
    $('pairingCard').hidden = true;
    $('pairingCode').textContent = '';
    $('pairingCountdown').textContent = '';
    $('pairingHint').textContent = '';
    $('password').value = '';
    $('showPassword').checked = false;
    $('password').type = 'password';
    show($('sessionError'), '');
    show($('formError'), message);
    setBusy(false);
  }

  function setBusy(next) {
    busy = next;
    for (const node of [$('server'), $('login'), $('password'), $('connectBtn')]) node.disabled = next;
    $('connectBtn').textContent = next ? '正在连接券商…' : '连接券商';
    if (!next) $('connectBtn').disabled = false;
  }

  async function connect(event) {
    event.preventDefault();
    if (busy) return;
    show($('formError'), '');
    const serverId = $('server').value;
    const login = $('login').value.trim();
    const password = $('password').value;
    if (!serverId) return show($('formError'), '请选择服务器');
    if (!/^\d{1,20}$/.test(login)) return show($('formError'), '账号必须是 MT5 的纯数字登录号');
    if (!password) return show($('formError'), '请输入密码');
    setBusy(true);
    show($('formStatus'), '正在连接券商并同步账户，可能需要数秒…');
    try {
      const data = await api('/api/connect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ serverId, login, password }),
      });
      token = data.token || '';
      session = data.session;
      $('password').value = '';
      $('showPassword').checked = false;
      $('password').type = 'password';
      show($('formStatus'), '');
      $('loginCard').hidden = true;
      $('accountCard').hidden = false;
      renderSession(session);
      startPolling();
      void refreshState(true);
    } catch (error) {
      show($('formStatus'), '');
      show($('formError'), error instanceof Error ? error.message : String(error));
    } finally {
      setBusy(false);
    }
  }

  async function disconnect() {
    if (busy) return;
    try {
      if (token) await api('/api/disconnect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    } catch { /* an expired session is already as good as disconnected */ }
    returnToLogin();
  }

  $('showPassword').addEventListener('change', () => {
    $('password').type = $('showPassword').checked ? 'text' : 'password';
  });
  $('server').addEventListener('change', updateServerHint);
  $('loginForm').addEventListener('submit', connect);
  $('disconnectBtn').addEventListener('click', disconnect);
  $('refreshBtn').addEventListener('click', () => void refreshState(true));
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && token) void refreshState();
  });

  void loadServers();
  window.setInterval(updatePairingCountdown, 1000);
})();
