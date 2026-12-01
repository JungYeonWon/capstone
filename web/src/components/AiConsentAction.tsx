"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "@/lib/api";
import { Button, ErrorText, Modal } from "@/components/ui";

type Tool = { operation: "mapping" | "search" | "summary" | "review"; target_id?: number; query?: string };
type Preview = { payload_preview: string; consent_digest: string; ai_available: boolean };

/** A preview never sends to the provider. Each execution requires a fresh confirmation. */
export default function AiConsentAction<T>({ tool, label, disabled = false, onResult }: {
  tool: Tool; label: string; disabled?: boolean; onResult: (result: T) => void;
}) {
  const identity = JSON.stringify(tool);
  const request = useRef(0);
  const [preview, setPreview] = useState<{ identity: string; data: Preview } | null>(null);
  const [agreed, setAgreed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => () => { request.current += 1; }, [identity]);
  const active = preview?.identity === identity ? preview.data : null;
  const close = () => { request.current += 1; setPreview(null); setAgreed(false); setBusy(false); };
  const load = async () => {
    const current = ++request.current;
    setBusy(true); setError(""); setAgreed(false);
    try {
      const data = await api.post<Preview>("/ai-tools/preview", tool);
      if (current === request.current) setPreview({ identity, data });
    } catch (e) { if (current === request.current) setError((e as Error).message); }
    finally { if (current === request.current) setBusy(false); }
  };
  const run = async () => {
    if (!active || !agreed || disabled || busy) return;
    const current = ++request.current;
    setBusy(true); setError("");
    try {
      const result = await api.post<T>("/ai-tools/run", { ...tool, use_ai: true, consent_digest: active.consent_digest });
      if (current === request.current) { onResult(result); setPreview(null); }
    } catch (e) {
      if (current === request.current) { setError((e as Error).message); setPreview(null); }
    } finally {
      if (current === request.current) { setAgreed(false); setBusy(false); }
    }
  };
  return <div className="space-y-2">
    <Button size="sm" variant="secondary" disabled={disabled} loading={busy} onClick={load}>{label}</Button>
    <ErrorText>{error}</ErrorText>
    {active && createPortal(<div role="dialog" aria-modal="true" aria-label="외부 AI 전송 내용 확인"><Modal open onClose={() => { if (!busy) close(); }} title="외부 AI 전송 내용 확인" className="max-w-2xl">
      <p className="mb-3 text-sm">아래 내용을 OpenAI에 전송합니다. 연락처 등 일부 정보는 자동 마스킹됩니다. 회사명·업무 내용 등 남은 기밀정보를 직접 확인하세요. 제안은 저장 전에 검토하세요.</p>
      <pre className="max-h-80 overflow-auto whitespace-pre-wrap rounded border border-line bg-gray-50 p-3 text-xs">{active?.payload_preview}</pre>
      {!active?.ai_available && <p role="status" className="mt-3 text-sm">외부 AI가 연결되지 않았습니다. 기본 작성·검색은 계속 사용할 수 있습니다.</p>}
      <label className="my-4 flex items-start gap-2 text-sm"><input type="checkbox" checked={agreed} disabled={busy} onChange={e => setAgreed(e.target.checked)} />표시된 내용을 확인했고, 외부 AI 전송에 동의합니다.</label>
      <div className="flex gap-2"><Button onClick={run} loading={busy} disabled={disabled || !agreed || !active?.ai_available}>동의하고 실행</Button><Button variant="secondary" onClick={close} disabled={busy}>취소</Button></div>
    </Modal></div>, document.body)}
  </div>;
}
