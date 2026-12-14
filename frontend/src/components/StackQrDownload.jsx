import React, { useState } from 'react';
import { Download } from 'lucide-react';
import { toast } from 'sonner';
import { downloadApiFile, apiError } from '../lib/api';

const StackQrDownload = ({ stackCode, group, label }) => {
  const [busy, setBusy] = useState(false);
  const batch = Boolean(group);
  const target = group || stackCode;
  const download = async () => {
    if (!target || busy) return;
    setBusy(true);
    try {
      const url = batch
        ? '/export/stack-qr-labels.pdf?group=' + encodeURIComponent(group)
        : '/export/stack-qr.png?stackCode=' + encodeURIComponent(stackCode);
      const safe = target.replace(/[^A-Za-z0-9_-]+/g, '-');
      await downloadApiFile(url, batch ? 'Stiker_QR_' + safe + '.pdf' : 'QR_' + safe + '.png');
      toast.success(batch ? 'PDF stiker QR berhasil diunduh' : 'QR PNG berhasil diunduh');
    } catch (error) {
      const body = error?.response?.data;
      let message = apiError(error);
      if (body instanceof Blob) {
        try { message = JSON.parse(await body.text()).detail || message; } catch {}
      }
      toast.error(typeof message === 'string' ? message : 'Download QR gagal');
    } finally { setBusy(false); }
  };
  return <button type="button" onClick={download} disabled={!target || busy}
    title={batch ? 'Unduh semua kode tumpukan termasuk yang kosong' : 'Unduh QR tumpukan dalam format PNG'}
    className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg border border-[#2563eb] text-[#93c5fd] text-xs font-semibold disabled:opacity-50">
    <Download size={15}/>{busy ? 'Menyiapkan QR…' : batch ? 'Download QR PDF ' + (label || group) : 'Download QR PNG'}
  </button>;
};
export default StackQrDownload;
