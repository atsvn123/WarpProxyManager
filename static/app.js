const $ = selector => document.querySelector(selector);
const proxiesEl = $('#proxies');
const createDialog = $('#create-dialog');
const editDialog = $('#edit-dialog');
const bulkEditDialog = $('#bulk-edit-dialog');
const progressDialog = $('#progress-dialog');
let proxies = [];
let selected = new Set();
let proxyStates = {};
const proxyChecks = new Map();
let statusTimer;
let bulkEditIds = [];
let failedEditIds = [];
let operationRunning = false;

function toast(message, duration = 3500) {
  const element = $('#toast');
  element.textContent = message;
  element.classList.add('show');
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => element.classList.remove('show'), duration);
}

async function copyText(value) {
  try {
    await navigator.clipboard.writeText(value);
  } catch {
    const input = document.createElement('textarea');
    input.value = value;
    input.style.position = 'fixed';
    input.style.opacity = '0';
    document.body.append(input);
    input.select();
    const copied = document.execCommand('copy');
    input.remove();
    if (!copied) throw Error('Trình duyệt không cho phép sao chép');
  }
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch('/api' + path, {
      ...options,
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) }
    });
  } catch (error) {
    throw Error(`Không kết nối được tới panel: ${error.message}`);
  }

  let data;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok) {
    const detail = data?.detail;
    const message = Array.isArray(detail)
      ? detail.map(item => `${(item.loc || []).slice(1).join('.')}: ${item.msg}`).join('; ')
      : detail;
    throw Error(message || `Lỗi HTTP ${response.status}`);
  }
  return data;
}

function text(tag, value, className) {
  const element = document.createElement(tag);
  element.textContent = value || '—';
  if (className) element.className = className;
  return element;
}

function button(title, label, handler, className = '') {
  const element = document.createElement('button');
  element.type = 'button';
  element.title = title;
  element.setAttribute('aria-label', title);
  element.textContent = label;
  if (className) element.className = className;
  element.onclick = handler;
  return element;
}

function setBusy(control, busy, label = '') {
  if (busy) {
    if (!control.dataset.original) control.dataset.original = control.innerHTML;
    control.disabled = true;
    control.innerHTML = `<span class="spinner" aria-hidden="true"></span><span>${label}</span>`;
  } else {
    control.disabled = false;
    if (control.dataset.original) {
      control.innerHTML = control.dataset.original;
      delete control.dataset.original;
    }
  }
}

function setState(proxyId, state, message = '') {
  proxyStates[proxyId] = { state, message };
  renderState(proxyId);
}

function renderState(proxyId) {
  const badge = document.querySelector(`[data-id="${proxyId}"] .live-state`);
  if (!badge) return;
  const operation = proxyStates[proxyId] || { state: 'live', message: '' };
  const labels = {
    live: 'LIVE', resetting: 'Deep Reset', reconnecting: 'Đang reconnect', checking: 'Đang test',
    rotating: 'Đang đổi endpoint', deleting: 'Đang xóa', error: 'Lỗi', offline: 'Offline',
    running: 'LIVE', exited: 'Offline', dead: 'Offline', created: 'Đang khởi động',
    restarting: 'Đang khởi động', paused: 'Tạm dừng'
  };
  badge.textContent = labels[operation.state] || operation.state;
  badge.className = `live-state state-${operation.state}`;
  badge.title = operation.message || '';
}

async function refreshStates() {
  try {
    const states = await api('/proxies/status');
    proxyStates = { ...proxyStates, ...states };
    proxies.forEach(proxy => renderState(proxy.id));
  } catch { /* Keep the last known state while the panel is temporarily unavailable. */ }
}

function updateSelectionUI() {
  const count = selected.size;
  $('#selected-count').textContent = count ? `(${count} đã chọn)` : '';
  $('#bulk-actions').hidden = count === 0;
  const boxes = [...document.querySelectorAll('.proxy-select')];
  const selectAll = $('#select-all');
  selectAll.disabled = boxes.length === 0;
  selectAll.checked = boxes.length > 0 && boxes.every(box => box.checked);
  selectAll.indeterminate = boxes.some(box => box.checked) && !selectAll.checked;
}

function visibleProxies() {
  const query = $('#proxy-search').value.trim().toLowerCase();
  return proxies.filter(proxy => [proxy.name, proxy.port, proxy.upstream_proxy_display]
    .some(value => String(value ?? '').toLowerCase().includes(query)));
}

function renderList() {
  const rows = visibleProxies();
  proxiesEl.replaceChildren();
  if (!rows.length) {
    proxiesEl.append(text('div', proxies.length ? 'Không tìm thấy proxy phù hợp.' : 'Chưa có proxy instance.', 'empty'));
  }
  rows.forEach(proxy => {
    proxiesEl.append(renderProxy(proxy));
    renderState(proxy.id);
  });
  updateSelectionUI();
}

function renderEgress(egress, result) {
  if (!result) return;
  const detail = result.ok ? result.region || 'Region chưa rõ' : result.detail || 'Không có egress';
  egress.replaceChildren(
    text('div', `IPv4 ${result.ipv4 || '—'} · IPv6 ${result.ipv6 || '—'}`, 'proxy-egress'),
    text('div', detail, `proxy-meta ${result.ok ? '' : 'error-text'}`)
  );
}

async function checkProxy(proxy) {
  setState(proxy.id, 'checking', 'Đang kiểm tra egress IPv4 và IPv6');
  try {
    const result = await api(`/proxies/${proxy.id}/check`, { method: 'POST' });
    const detail = result.ok
      ? result.region || 'Region chưa rõ'
      : result.detail || 'Không có egress';
    proxyChecks.set(proxy.id, result);
    const egress = document.querySelector(`[data-id="${proxy.id}"] .egress`);
    if (egress) renderEgress(egress, result);
    setState(proxy.id, result.ok ? 'live' : 'error', detail);
    return { proxy, result };
  } catch (error) {
    setState(proxy.id, 'error', error.message);
    return { proxy, error: error.message };
  }
}

async function resetProxy(proxy) {
  setState(proxy.id, 'resetting', 'Đang đăng ký identity mới với Cloudflare');
  toast(`Đang Deep Reset: ${proxy.name}`, 60000);
  try {
    const result = await api(`/proxies/${proxy.id}/reset-keys`, { method: 'POST' });
    const message = result.ipv4_changed
      ? `IPv4 đã đổi: ${result.previous_ipv4} → ${result.ipv4}`
      : `Identity mới hoạt động; IPv4 hiện tại: ${result.ipv4}${result.previous_ipv4 ? ' (Cloudflare cấp lại cùng IP)' : ''}`;
    setState(proxy.id, 'live', message);
    toast(`${proxy.name}: ${message}`, 6000);
  } catch (error) {
    setState(proxy.id, 'error', error.message);
    toast(`Deep Reset thất bại: ${error.message}`, 6000);
  }
}

async function reconnectProxy(proxy) {
  setState(proxy.id, 'reconnecting', 'Đang disconnect/connect với identity hiện tại');
  toast(`Đang Reset IP: ${proxy.name}`, 60000);
  try {
    await api(`/proxies/${proxy.id}/reconnect`, { method: 'POST' });
    setState(proxy.id, 'live', 'Đã reconnect; identity và license được giữ nguyên');
    toast(`Đã Reset IP: ${proxy.name}`);
  } catch (error) {
    setState(proxy.id, 'error', error.message);
    toast(`Reset IP thất bại: ${error.message}`, 6000);
  }
}

function renderProxy(proxy) {
  const item = document.createElement('article');
  item.className = 'proxy';
  item.dataset.id = proxy.id;

  const select = document.createElement('input');
  select.type = 'checkbox';
  select.className = 'proxy-select';
  select.checked = selected.has(proxy.id);
  select.setAttribute('aria-label', `Chọn ${proxy.name}`);
  select.onchange = () => {
    select.checked ? selected.add(proxy.id) : selected.delete(proxy.id);
    updateSelectionUI();
  };

  const main = document.createElement('div');
  main.className = 'proxy-main';
  main.append(text('div', proxy.name, 'proxy-name'));
  const state = text('span', '', 'live-state');
  state.classList.add('state-offline');
  main.append(state, text('div', `Cổng ${proxy.port}`, 'proxy-meta'));

  const endpoint = document.createElement('div');
  endpoint.className = 'endpoint';
  endpoint.append(
    text('div', proxy.protocol === 'masque'
      ? (proxy.force_masque_quic ? 'MASQUE · QUIC bắt buộc' : 'Tunnel MASQUE')
      : `Endpoint ${proxy.endpoint}`, 'proxy-meta'),
    text('div', proxy.ipv6 ? 'Dual-stack' : 'IPv4', 'proxy-meta')
  );
  if (proxy.has_upstream_proxy) endpoint.append(text('div', `SOCKS5 upstream ${proxy.upstream_proxy_display}`, 'proxy-meta'));

  const connect = document.createElement('div');
  connect.className = 'proxy-connect';
  connect.append(text('code', proxy.connect, 'connect-url'));

  const egress = document.createElement('div');
  egress.className = 'egress';
  egress.append(text('div', 'Chưa kiểm tra', 'proxy-egress'));
  renderEgress(egress, proxyChecks.get(proxy.id));

  const actions = document.createElement('div');
  actions.className = 'proxy-actions';
  const test = button('Kiểm tra IP', '◎', async event => {
    const control = event.currentTarget;
    setBusy(control, true, '');
    toast(`Đang check IP: ${proxy.name}`, 60000);
    const { result, error } = await checkProxy(proxy);
    toast(result?.ok ? `Check xong: ${proxy.name}` : `Check lỗi: ${error || result?.detail || proxy.name}`);
    setBusy(control, false);
  });

  const reset = button('Deep Reset: đăng ký identity WARP mới; có thể bị giới hạn license', 'Deep Reset', async event => {
    const control = event.currentTarget;
    if (!confirm(`Deep Reset ${proxy.name}: tạo identity WARP mới. Việc đăng ký thiết bị có thể bị giới hạn bởi license; IP khác không được đảm bảo. Tiếp tục?`)) return;
    setBusy(control, true, 'Deep Reset...');
    await resetProxy(proxy);
    setBusy(control, false);
  }, 'deep-reset-button');

  const reconnect = button('Reset IP: disconnect/connect lại, giữ keys và license', 'Reset IP', async event => {
    const control = event.currentTarget;
    setBusy(control, true, 'Đang kết nối');
    await reconnectProxy(proxy);
    setBusy(control, false);
  }, 'reset-ip-button');

  const edit = button('Sửa tên, port, license và IPv6', '✎', () => {
    const form = $('#edit-form');
    form.elements.id.value = proxy.id;
    form.elements.name.value = proxy.name;
    form.elements.port.value = proxy.port;
    form.elements.warp_license.value = '';
    form.elements.warp_license.disabled = false;
    form.elements.clear_warp_license.checked = false;
    form.elements.upstream_proxy.value = '';
    form.elements.upstream_proxy.disabled = false;
    form.elements.clear_upstream_proxy.checked = false;
    form.elements.force_masque_quic.checked = Boolean(proxy.force_masque_quic);
    form.elements.ipv6.checked = Boolean(proxy.ipv6);
    $('#edit-progress').hidden = true;
    editDialog.showModal();
  });

  const rotate = proxy.protocol === 'wireguard'
    ? button('Đổi WireGuard endpoint', '↻', async event => {
      const control = event.currentTarget;
      setBusy(control, true, '');
      setState(proxy.id, 'rotating', 'Đang đổi WireGuard endpoint');
      toast(`Đang đổi endpoint: ${proxy.name}`, 60000);
      try {
        await api(`/proxies/${proxy.id}/rotate`, { method: 'POST' });
        setState(proxy.id, 'live');
        toast(`Đã đổi endpoint: ${proxy.name}`);
      } catch (error) {
        setState(proxy.id, 'error', error.message);
        toast(error.message);
      } finally { setBusy(control, false); }
    })
    : null;

  const copy = button('Sao chép SOCKS5 URL', '⧉', async event => {
    const control = event.currentTarget;
    setBusy(control, true, '');
    try { await copyText(proxy.connect); toast(`Đã sao chép: ${proxy.name}`); }
    catch (error) { toast(error.message); }
    finally { setBusy(control, false); }
  });

  const remove = button('Xóa proxy', '×', async event => {
    if (!confirm(`Xóa ${proxy.name} và dữ liệu tunnel?`)) return;
    const control = event.currentTarget;
    setBusy(control, true, '');
    setState(proxy.id, 'deleting', 'Đang xóa container và tunnel volume');
    toast(`Đang xóa: ${proxy.name}`, 60000);
    try {
      await api(`/proxies/${proxy.id}`, { method: 'DELETE' });
      toast(`Đã xóa: ${proxy.name}`);
      await load();
    } catch (error) { setState(proxy.id, 'error', error.message); toast(error.message); }
    finally { setBusy(control, false); }
  });

  actions.append(test, reconnect, reset, edit);
  if (rotate) actions.append(rotate);
  actions.append(copy, remove);
  item.append(select, main, endpoint, connect, egress, actions);
  return item;
}

async function load(showBusy = false) {
  const refresh = $('#refresh');
  if (showBusy) setBusy(refresh, true, 'Đang tải');
  try {
    proxies = await api('/proxies');
    const ids = new Set(proxies.map(proxy => proxy.id));
    selected = new Set([...selected].filter(id => ids.has(id)));
    for (const id of proxyChecks.keys()) {
      if (!ids.has(id)) proxyChecks.delete(id);
    }
    $('#connection').textContent = 'Đã kết nối';
    $('.connection i').style.background = '#27a66d';
    $('#total').textContent = proxies.length;
    $('#running').textContent = proxies.filter(proxy => proxy.status === 'running').length;
    $('#ipv6').textContent = proxies.filter(proxy => proxy.ipv6).length;
    renderList();
    await refreshStates();
  } catch (error) {
    $('#connection').textContent = 'Lỗi kết nối';
    $('.connection i').style.background = '#ce6459';
    proxiesEl.replaceChildren(text('div', error.message, 'empty'));
    toast(error.message);
  } finally { if (showBusy) setBusy(refresh, false); }
}

async function runConcurrent(items, concurrency, task, onProgress) {
  let next = 0;
  let complete = 0;
  const results = new Array(items.length);
  async function worker() {
    while (true) {
      const index = next++;
      if (index >= items.length) return;
      try { results[index] = await task(items[index], index); }
      catch (error) { results[index] = { error: error.message }; }
      complete++;
      onProgress(complete, items.length);
    }
  }
  await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, worker));
  return results;
}

$('#new').onclick = () => createDialog.showModal();
document.querySelectorAll('.close').forEach(control => control.onclick = () => control.closest('dialog').close());
$('#refresh').onclick = () => load(true);
$('#proxy-search').oninput = renderList;

async function streamOperation(path, body, onEvent) {
  const response = await fetch(`/api${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  });
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const detail = data?.detail;
    throw Error(Array.isArray(detail) ? detail.map(item => item.msg).join(', ') : detail || `Lỗi HTTP ${response.status}`);
  }

  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      pending += value;
      const lines = pending.split('\n');
      pending = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        const event = JSON.parse(line);
        if (event.type === 'log') onEvent(event);
        if (event.type === 'error') throw Error(event.message);
        if (event.type === 'result') return event.result;
      }
    }
    throw Error('Mất kết nối với luồng tiến trình. Làm mới danh sách để kiểm tra kết quả.');
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function appendProgress(message, level = 'info') {
  const log = $('#operation-log');
  const time = new Date().toLocaleTimeString('vi-VN');
  log.append(text('div', `[${time}] ${message}`, `log-${level}`));
  if ($('#follow-progress').checked) log.scrollTop = log.scrollHeight;
}

async function runOperation(title, path, body, total, summarize) {
  operationRunning = true;
  failedEditIds = [];
  $('#new').disabled = true;
  $('#bulk-edit').disabled = true;
  $('#show-progress').hidden = false;
  $('#select-failed').hidden = true;
  $('#hide-progress').textContent = 'Thu gọn';
  $('#progress-title').textContent = title;
  $('#progress-summary').textContent = `Đã xử lý 0/${total} proxy`;
  $('#operation-log').replaceChildren();
  const progress = $('#operation-progress');
  progress.max = total;
  progress.value = 0;
  if (!progressDialog.open) progressDialog.showModal();
  appendProgress('Đang gửi yêu cầu đến máy chủ…');
  try {
    const result = await streamOperation(path, body, event => {
      appendProgress(event.message, event.level);
      if (event.completed !== null) {
        progress.max = event.total;
        progress.value = event.completed;
        $('#progress-summary').textContent = `Đã xử lý ${event.completed}/${event.total} proxy`;
      }
    });
    failedEditIds = result.failed_ids || [];
    $('#select-failed').hidden = failedEditIds.length === 0;
    $('#progress-summary').textContent = summarize(result);
    return result;
  } catch (error) {
    appendProgress(error.message, 'error');
    $('#progress-summary').textContent = 'Yêu cầu gặp lỗi';
  } finally {
    $('#hide-progress').textContent = 'Đóng';
    if (!progressDialog.open) toast($('#progress-summary').textContent);
    await load();
    operationRunning = false;
    $('#new').disabled = false;
    $('#bulk-edit').disabled = false;
  }
}

$('#show-progress').onclick = () => progressDialog.showModal();
$('#follow-progress').onchange = event => {
  const log = $('#operation-log');
  if (event.currentTarget.checked) log.scrollTop = log.scrollHeight;
};
$('#copy-progress').onclick = async () => {
  try {
    await copyText([...$('#operation-log').children].map(line => line.textContent).join('\n'));
    $('#copy-progress').textContent = 'Đã sao chép';
    setTimeout(() => { $('#copy-progress').textContent = 'Sao chép log'; }, 1800);
  } catch (error) {
    $('#progress-summary').textContent = error.message;
  }
};
$('#select-failed').onclick = () => {
  selected = new Set(failedEditIds.filter(id => proxies.some(proxy => proxy.id === id)));
  $('#proxy-search').value = '';
  renderList();
  progressDialog.close();
};

document.querySelectorAll('[data-mode]').forEach(control => control.onclick = () => {
  document.querySelectorAll('[data-mode]').forEach(item => item.classList.toggle('active', item === control));
  const bulk = control.dataset.mode === 'bulk';
  $('.single-fields').hidden = bulk;
  $('.bulk-fields').hidden = !bulk;
  $('#create-form [name=name]').required = !bulk;
  $('#create-form [name=port]').required = !bulk;
  $('#create-form [name=name_prefix]').required = bulk;
  $('#create-form [name=start_port]').required = bulk;
  $('#create-form [name=count]').required = bulk;
  $('#create-form .primary').textContent = bulk ? 'Tạo hàng loạt' : 'Tạo proxy';
});

$('#create-form').onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = new FormData(form);
  const bulk = !$('.bulk-fields').hidden;
  const body = bulk
    ? { name_prefix: values.get('name_prefix'), start_port: Number(values.get('start_port')), count: Number(values.get('count')) }
    : { name: values.get('name'), port: Number(values.get('port')) };
  body.ipv6 = values.has('ipv6');
  body.warp_license = values.get('warp_license') || null;
  body.upstream_proxy = values.get('upstream_proxy')?.trim() || null;
  body.force_masque_quic = values.has('force_masque_quic');
  if (values.get('endpoint')) body.endpoint = values.get('endpoint');
  if (operationRunning) return;
  createDialog.close();
  const result = await runOperation(bulk ? 'Tạo proxy hàng loạt' : 'Tạo proxy',
    bulk ? '/proxies/bulk/stream' : '/proxies/create/stream', body, bulk ? body.count : 1,
    result => `Đã tạo ${result.created} proxy · ${result.failed} lỗi`);
  if (result && !result.failed) form.reset();
};

$('#edit-form').onsubmit = async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = new FormData(form);
  const proxyId = values.get('id');
  const body = {
    name: values.get('name'),
    port: Number(values.get('port')),
    ipv6: values.has('ipv6'),
    warp_license: values.get('warp_license') || null,
    clear_warp_license: values.has('clear_warp_license'),
    upstream_proxy: values.get('upstream_proxy')?.trim() || null,
    clear_upstream_proxy: values.has('clear_upstream_proxy')
  };
  if (!form.elements.force_masque_quic.disabled) body.force_masque_quic = values.has('force_masque_quic');
  const submit = form.querySelector('[type="submit"]');
  setBusy(submit, true, 'Đang cập nhật');
  $('#edit-progress').hidden = false;
  $('#edit-progress').textContent = 'Đang cập nhật cấu hình và khởi động lại container...';
  setState(proxyId, 'restarting', 'Updating settings and restarting container');
  toast('Đang cập nhật và restart proxy...', 60000);
  try {
    await api(`/proxies/${proxyId}`, { method: 'PUT', body: JSON.stringify(body) });
    editDialog.close();
    toast('Đã cập nhật và restart proxy');
    await load();
  } catch (error) {
    setState(proxyId, 'error', error.message);
    toast(`Cập nhật thất bại: ${error.message}`, 6000);
    await load();
  } finally {
    setBusy(submit, false);
    $('#edit-progress').hidden = true;
  }
};

$('#edit-form [name="clear_warp_license"]').onchange = event => {
  $('#edit-form [name="warp_license"]').disabled = event.currentTarget.checked;
};

$('#edit-form [name="clear_upstream_proxy"]').onchange = event => {
  $('#edit-form [name="upstream_proxy"]').disabled = event.currentTarget.checked;
};

$('#select-all').onchange = event => {
  const checked = event.currentTarget.checked;
  document.querySelectorAll('.proxy-select').forEach(box => {
    box.checked = checked;
    const id = box.closest('.proxy').dataset.id;
    if (checked) selected.add(id);
    else selected.delete(id);
  });
  updateSelectionUI();
};

$('#clear-selection').onclick = () => {
  selected.clear();
  document.querySelectorAll('.proxy-select').forEach(box => { box.checked = false; });
  updateSelectionUI();
};

const bulkEditForm = $('#bulk-edit-form');
function updateBulkEditFields() {
  const fields = bulkEditForm.elements;
  const replaceUpstream = !fields.upstream_action.disabled && fields.upstream_action.value === 'set';
  const replaceLicense = !fields.license_action.disabled && fields.license_action.value === 'set';
  $('#bulk-upstream-field').hidden = fields.upstream_proxy.disabled = !replaceUpstream;
  $('#bulk-license-field').hidden = fields.warp_license.disabled = !replaceLicense;
  fields.upstream_proxy.required = replaceUpstream;
  fields.warp_license.required = replaceLicense;
  const hasChanges = fields.name_prefix.value.trim() || fields.ipv6.value || fields.quic.value
    || fields.upstream_action.value !== 'keep' || fields.license_action.value !== 'keep';
  bulkEditForm.querySelector('[type="submit"]').disabled = !hasChanges
    || (replaceUpstream && !fields.upstream_proxy.value.trim())
    || (replaceLicense && !fields.warp_license.value.trim());
}

$('#bulk-edit').onclick = () => {
  const rows = proxies.filter(proxy => selected.has(proxy.id)).sort((left, right) => left.port - right.port);
  if (!rows.length || operationRunning) return;
  bulkEditIds = rows.map(proxy => proxy.id);
  const preview = rows.slice(0, 3).map(proxy => proxy.name).join(', ');
  $('#bulk-edit-targets').textContent = `${rows.length} proxy đã chọn · ${preview}${rows.length > 3 ? ', …' : ''}`;
  bulkEditForm.reset();
  updateBulkEditFields();
  bulkEditDialog.showModal();
};
bulkEditForm.oninput = updateBulkEditFields;
bulkEditForm.onchange = updateBulkEditFields;

bulkEditForm.onsubmit = async event => {
  event.preventDefault();
  if (operationRunning) return;
  const values = new FormData(bulkEditForm);
  const body = { ids: bulkEditIds, name_prefix: values.get('name_prefix').trim() || null };
  if (values.get('ipv6')) body.ipv6 = values.get('ipv6') === 'true';
  if (values.get('quic')) body.force_masque_quic = values.get('quic') === 'true';
  if (values.get('upstream_action') === 'clear') body.clear_upstream_proxy = true;
  if (values.get('upstream_action') === 'set') body.upstream_proxy = values.get('upstream_proxy').trim();
  if (values.get('license_action') === 'clear') body.clear_warp_license = true;
  if (values.get('license_action') === 'set') body.warp_license = values.get('warp_license').trim();
  bulkEditDialog.close();
  await runOperation('Sửa proxy hàng loạt', '/proxies/bulk/edit', body, body.ids.length,
    result => `Hoàn tất ${result.updated} proxy · ${result.failed} lỗi`);
};

$('#bulk-copy').onclick = async event => {
  const control = event.currentTarget;
  setBusy(control, true, 'Đang copy');
  try {
    const rows = proxies.filter(proxy => selected.has(proxy.id));
    await copyText(rows.map(proxy => proxy.connect).join('\n'));
    toast(`Đã sao chép ${rows.length} proxy`);
  } catch (error) { toast(error.message); }
  finally { setBusy(control, false); }
};

$('#bulk-test').onclick = async event => {
  const control = event.currentTarget;
  const rows = proxies.filter(proxy => selected.has(proxy.id));
  setBusy(control, true, 'Đang test');
  toast(`Đang test ${rows.length} proxy song song...`, 60000);
  try {
  const results = await runConcurrent(rows, 8, checkProxy, (complete, total) => {
    control.querySelector('span:last-child').textContent = `Đang test ${complete}/${total}`;
    toast(`Đang test song song: ${complete}/${total}`, 60000);
  });
  const passed = results.filter(item => item?.result?.ok).length;
  toast(`Test xong ${passed}/${rows.length} proxy hoạt động`);
  } finally { setBusy(control, false); }
};

$('#bulk-reset').onclick = async event => {
  const rows = proxies.filter(proxy => selected.has(proxy.id));
  if (!confirm(`Deep Reset ${rows.length} proxy? Đăng ký identity mới có thể bị giới hạn bởi license.`)) return;
  const control = event.currentTarget;
  setBusy(control, true, 'Deep Reset');
  let complete = 0;
  try {
    await runConcurrent(rows, 2, async proxy => {
      setState(proxy.id, 'resetting', 'Đang đăng ký identity mới');
      toast(`Đang Deep Reset: ${proxy.name}`, 60000);
      try {
        const result = await api(`/proxies/${proxy.id}/reset-keys`, { method: 'POST' });
        const message = result.ipv4_changed
          ? `IPv4 ${result.previous_ipv4} → ${result.ipv4}`
          : `IPv4 ${result.ipv4}; Cloudflare cấp lại cùng IP`;
        setState(proxy.id, 'live', message);
        return { ok: true, message };
      } catch (error) {
        setState(proxy.id, 'error', error.message);
        return { error: error.message };
      }
    }, count => {
      complete = count;
      control.querySelector('span:last-child').textContent = `Deep Reset ${complete}/${rows.length}`;
    });
    const changes = rows.map(proxy => `${proxy.name}: ${proxyStates[proxy.id]?.message || 'reset xong'}`).join(' | ');
    toast(`Deep Reset hoàn tất cho ${complete}/${rows.length}. ${changes}`, 8000);
  } finally { setBusy(control, false); }
};

$('#bulk-reconnect').onclick = async event => {
  const rows = proxies.filter(proxy => selected.has(proxy.id));
  if (!confirm(`Reset IP cho ${rows.length} proxy bằng disconnect/connect? Keys và license sẽ được giữ nguyên.`)) return;
  const control = event.currentTarget;
  setBusy(control, true, 'Đang kết nối');
  try {
    await runConcurrent(rows, 8, async proxy => {
      setState(proxy.id, 'reconnecting', 'Đang reconnect; giữ nguyên identity');
      try {
        await api(`/proxies/${proxy.id}/reconnect`, { method: 'POST' });
        setState(proxy.id, 'live', 'Reconnected; identity và license được giữ nguyên');
        return { ok: true };
      } catch (error) {
        setState(proxy.id, 'error', error.message);
        return { error: error.message };
      }
    }, (complete, total) => {
      control.querySelector('span:last-child').textContent = `Đang reconnect ${complete}/${total}`;
      toast(`Đang Reset IP: ${complete}/${total}`, 60000);
    });
    toast(`Đã Reset IP cho ${rows.length} proxy`);
  } finally { setBusy(control, false); }
};

$('#bulk-delete').onclick = async event => {
  const rows = proxies.filter(proxy => selected.has(proxy.id));
  if (!confirm(`Xóa ${rows.length} proxy đã chọn?`)) return;
  const control = event.currentTarget;
  setBusy(control, true, 'Đang xóa');
  let removed = 0;
  try {
    for (const [index, proxy] of rows.entries()) {
      control.querySelector('span:last-child').textContent = `Đang xóa ${index + 1}/${rows.length}`;
      setState(proxy.id, 'deleting', 'Đang xóa container và tunnel volume');
      try { await api(`/proxies/${proxy.id}`, { method: 'DELETE' }); removed++; }
      catch (error) { setState(proxy.id, 'error', error.message); }
    }
    toast(`Đã xóa ${removed}/${rows.length} proxy`);
    await load();
  } finally { setBusy(control, false); }
};

async function init() {
  try {
    const config = await api('/config');
    for (const endpoint of config.endpoints) {
      const option = document.createElement('option');
      option.value = endpoint;
      option.textContent = endpoint;
      $('#endpoint').append(option);
    }
    if (config.tunnel_protocol === 'masque') $('#endpoint-field').hidden = true;
    for (const input of document.querySelectorAll('[name="force_masque_quic"]')) {
      input.disabled = config.tunnel_protocol !== 'masque';
      input.closest('.masque-quic-field').hidden = input.disabled;
    }
    if (config.tunnel_protocol === 'masque') {
      for (const field of document.querySelectorAll('.bulk-masque-field')) {
        field.hidden = false;
        field.querySelectorAll('select').forEach(select => { select.disabled = false; });
      }
    }
  } catch (error) { toast(error.message); }
  await load();
  statusTimer = setInterval(refreshStates, 2000);
}

init();
