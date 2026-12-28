import axios from 'axios';

const configuredBackend = (process.env.REACT_APP_BACKEND_URL || '').replace(/\/$/, '');

const api = axios.create({
  // Railway production serves frontend and API from the same domain.
  // REACT_APP_BACKEND_URL remains optional for local development.
  baseURL: `${configuredBackend}/api`,
  withCredentials: true,
  timeout: 45000,
});

const MUTATING_METHODS = new Set(['post', 'put', 'patch', 'delete']);
const VALID_STACK_CODE = /^(?:1[7-9]|2[0-4]|MP1)\/[ABC]\d{2}$/i;

const parsePayload = (value) => {
  if (!value) return {};
  if (typeof value === 'string') {
    try { return JSON.parse(value); } catch (_) { return {}; }
  }
  return value;
};

const hashText = (value) => {
  let hash = 2166136261;
  const text = String(value || '');
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0).toString(36);
};

const newRequestId = () => {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
  return `${Date.now()}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
};

const idempotencyStorageKey = (config) => {
  const method = String(config.method || 'get').toLowerCase();
  const payload = typeof config.data === 'string' ? config.data : JSON.stringify(config.data ?? null);
  return `bulog_idem_${hashText(`${method}|${config.url || ''}|${payload}`)}`;
};

const clearIdempotencyKey = (config) => {
  const key = config?.__bulogIdempotencyStorageKey;
  if (key) sessionStorage.removeItem(key);
};

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('bulog_token');
  if (token) config.headers.Authorization = `Bearer ${token}`;

  const method = String(config.method || 'get').toLowerCase();
  const path = String(config.url || '').split('?')[0];

  // Penerimaan stok Baik harus menunjuk tumpukan fisik yang spesifik.
  // Jangan lagi membiarkan nilai generik seperti "GBB 18" lolos sebagai fallback.
  if (method === 'post' && path === '/receipts') {
    const payload = parsePayload(config.data);
    const invalidItem = (payload.items || []).find((item) => {
      const goodQty = Number(item.goodQty ?? (String(payload.kondisi || 'BAIK').toUpperCase() === 'BAIK' ? item.qty : 0) ?? 0);
      return goodQty > 0 && !VALID_STACK_CODE.test(String(item.stackCode || '').trim());
    });
    if (invalidItem) {
      const error = new Error('Tumpukan penerimaan wajib dipilih untuk setiap stok Baik');
      error.response = { status: 400, data: { detail: 'Tumpukan penerimaan wajib dipilih untuk setiap stok Baik (contoh 18/A01).' } };
      return Promise.reject(error);
    }
  }

  if (MUTATING_METHODS.has(method)) {
    const storageKey = idempotencyStorageKey(config);
    let requestId = sessionStorage.getItem(storageKey);
    if (!requestId) {
      requestId = newRequestId();
      sessionStorage.setItem(storageKey, requestId);
    }
    config.headers['X-Idempotency-Key'] = requestId;
    config.__bulogIdempotencyStorageKey = storageKey;
  }

  return config;
});

api.interceptors.response.use(
  (response) => {
    clearIdempotencyKey(response.config);
    return response;
  },
  (error) => {
    // Bila server sudah menjawab, request aman untuk diberi ID baru pada submit berikutnya.
    // Untuk network timeout/disconnect, kunci dipertahankan sehingga retry memakai ID yang sama.
    if (error?.response) {
      const detail = String(error.response?.data?.detail || '').toLowerCase();
      const stillProcessing = error.response.status === 409 && detail.includes('sedang diproses');
      if (!stillProcessing) clearIdempotencyKey(error.config);
    }
    return Promise.reject(error);
  },
);

export const setToken = (token) => {
  if (token) localStorage.setItem('bulog_token', token);
  else localStorage.removeItem('bulog_token');
};

export const downloadApiFile = async (path, fallbackName = 'download.xlsx') => {
  const response = await api.get(path, { responseType: 'blob' });
  const disposition = response.headers?.['content-disposition'] || '';
  const match = disposition.match(/filename="?([^";]+)"?/i);
  const filename = match?.[1] || fallbackName;

  const url = URL.createObjectURL(response.data);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
  return filename;
};

// Keep the PDF alive until the operator closes the preview, including after
// print cancellation. A hidden iframe can be removed before Chrome prints.
let currentSlip = null;

const showSlip = async (path) => {
  if (currentSlip?.dialog.open) {
    currentSlip.dialog.focus();
    return;
  }
  const title = path.includes('/bon-muat') ? 'Bon Muat' : 'Surat Jalan';
  const dialog = document.createElement('dialog');
  dialog.setAttribute('aria-label', title);
  dialog.style.cssText = 'position:fixed;inset:0;margin:auto;width:min(96vw,1100px);height:92vh;max-width:98vw;max-height:96vh;background:#122238;color:white;padding:0;border:1px solid #475569;border-radius:12px;box-shadow:0 10px 50px #0009';
  const header = document.createElement('div');
  header.style.cssText = 'display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:12px;font-size:14px';
  const label = document.createElement('strong');
  label.textContent = title;
  label.style.marginRight = 'auto';
  header.append(label);
  const add = (type, text) => {
    const button = document.createElement(type);
    if (type === 'button') button.type = 'button';
    button.textContent = text;
    button.style.cssText = 'border-radius:6px;background:#294568;color:white;padding:8px 12px;cursor:pointer';
    header.append(button);
    return button;
  };
  const print = add('button', 'Cetak');
  print.style.background = '#1d4ed8';
  const open = add('a', 'Buka PDF');
  open.target = '_blank';
  open.rel = 'noopener noreferrer';
  const download = add('a', 'Unduh PDF');
  const close = add('button', 'Tutup');
  const status = document.createElement('div');
  status.setAttribute('role', 'status');
  status.style.cssText = 'padding:0 12px 10px;font-size:13px;color:#dbeafe';
  const frame = document.createElement('iframe');
  frame.title = title;
  frame.style.cssText = 'width:100%;flex:1;min-height:0;border:0;background:white';
  const panel = document.createElement('div');
  panel.style.cssText = 'display:flex;flex-direction:column;height:100%';
  panel.append(header, status);
  dialog.append(panel);
  document.body.append(dialog);
  let url;
  const controller = new AbortController();
  close.onclick = () => dialog.close();
  dialog.onclose = () => {
    controller.abort();
    if (currentSlip?.dialog === dialog) currentSlip = null;
    dialog.remove();
    if (url) URL.revokeObjectURL(url);
  };
  const hint = 'Jika dialog cetak tidak muncul, pilih Buka PDF lalu tekan Ctrl+P atau pilih Unduh PDF.';
  const requestPrint = () => {
    status.textContent = hint;
    try {
      frame.contentWindow.focus();
      frame.contentWindow.print();
    } catch {
      status.textContent = 'Browser tidak mengizinkan cetak langsung. ' + hint;
    }
  };
  const fetchSlip = async () => {
    print.hidden = open.hidden = download.hidden = true;
    status.textContent = 'Menyiapkan ' + title + '…';
    try {
      const response = await api.get(path, { responseType: 'blob', signal: controller.signal });
      if (!dialog.open) return;
      const data = response.data;
      if (await data.slice(0, 5).text() !== '%PDF-' || !(await data.slice(-1024).text()).includes('%%EOF')) {
        throw new Error('PDF tidak lengkap. Silakan coba lagi.');
      }
      if (!dialog.open) return;
      const name = response.headers?.['content-disposition']?.match(/filename="?([^";]+)"?/i)?.[1];
      download.download = name || title + '.pdf';
      url = URL.createObjectURL(data);
      open.href = download.href = url;
      open.hidden = download.hidden = false;
      status.textContent = hint;
      print.textContent = 'Cetak';
      print.onclick = requestPrint;
      frame.onload = () => {
        if (!dialog.open) return;
        frame.onload = null;
        print.hidden = false;
        requestPrint();
      };
      frame.src = url;
      panel.append(frame);
    } catch (error) {
      if (controller.signal.aborted) return;
      const body = error.response?.data;
      let detail;
      if (body instanceof Blob) {
        try { detail = JSON.parse(await body.text()).detail; } catch { /* Non-JSON response */ }
      }
      status.textContent = typeof detail === 'string' ? detail :
        (error.config ? apiError(error) : error.message) || 'Gagal memuat PDF.';
      print.textContent = 'Coba lagi';
      print.onclick = fetchSlip;
      print.hidden = false;
    }
  };
  dialog.showModal();
  currentSlip = { dialog };
  await fetchSlip();
};

export const printApiFile = async (path) => {
  if (/^\/export\/(bon-muat-v2|bon-muat|surat-jalan)\//.test(path)) return showSlip(path);
  const response = await api.get(path, { responseType: 'blob' });
  const url = URL.createObjectURL(response.data);
  const frame = document.createElement('iframe');
  frame.style.position = 'fixed'; frame.style.right = '0'; frame.style.bottom = '0'; frame.style.width = '0'; frame.style.height = '0'; frame.style.border = '0';
  frame.src = url;
  document.body.appendChild(frame);
  frame.onload = () => { frame.contentWindow?.focus(); frame.contentWindow?.print(); setTimeout(() => { frame.remove(); URL.revokeObjectURL(url); }, 1200); };
};

export const apiError = (e) => {
  const detail = e?.response?.data?.detail;
  const requestId = e?.response?.data?.requestId || e?.response?.headers?.['x-request-id'];
  if (typeof detail === 'string') return requestId ? `${detail} (ID: ${requestId})` : detail;
  if (Array.isArray(detail)) return detail.map((d) => d?.msg || JSON.stringify(d)).join(' ');
  if (e?.code === 'ECONNABORTED') return 'Koneksi ke server melewati batas waktu. Coba ulang; sistem akan memakai kunci transaksi yang sama agar tidak tercatat ganda.';
  if (!e?.response) return navigator.onLine === false
    ? 'Perangkat sedang offline. Jangan membuat transaksi baru sampai koneksi kembali.'
    : 'Koneksi ke server terputus. Coba ulang; transaksi yang sama dilindungi dari pencatatan ganda.';
  return e?.message || 'Terjadi kesalahan';
};

export default api;
