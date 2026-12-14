import React, { useState } from 'react';
import { QrCode } from 'lucide-react';
import { toast } from 'sonner';
import api, { apiError } from '../lib/api';

const StackViewLinkButton = ({ stackCode }) => {
  const [busy, setBusy] = useState(false);
  const open = async () => {
    // Open synchronously to keep the browser's popup policy happy.
    const tab = window.open('', '_blank');
    if (!tab) return toast.error('Izinkan tab baru untuk melihat kartu digital.');
    tab.opener = null;
    setBusy(true);
    try {
      const { data } = await api.get('/stack-view-links', { params: { stackCode } });
      const url = new URL(data.url);
      if (url.protocol !== 'https:' || url.pathname !== '/lihat-tumpukan') throw new Error('Tautan QR tidak valid');
      tab.location.replace(url.href);
    } catch (error) { tab.close(); toast.error(apiError(error)); }
    finally { setBusy(false); }
  };
  return <button type="button" onClick={open} disabled={busy || !stackCode} title="Lihat kartu digital (tanpa login)" className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg border border-[#294263] text-[#93c5fd] text-xs font-semibold disabled:opacity-50"><QrCode size={15}/>{busy ? 'Memuat…' : 'Lihat QR'}</button>;
};
export default StackViewLinkButton;
