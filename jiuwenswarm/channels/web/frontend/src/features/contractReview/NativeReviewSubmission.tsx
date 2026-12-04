import { useId, useLayoutEffect, useRef, useState, type ChangeEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { toast } from '../../components/ui/Toast/toastStore';
import { generateUuidV4 } from '../../utils/uuid';

const ROLES = ['contract', 'bill-of-quantities', 'drawing', 'schedule'] as const;
const MAX_FILES = 8;
const MAX_FILE_BYTES = 32 * 1024 * 1024;
const UPLOAD_CHUNK_BYTES = 512 * 1024;
const inFlightDrafts = new Set<string>();

type Role = (typeof ROLES)[number];
type FileRef = { fileRef: string; role: Role };
type Request = (method: string, params: Record<string, unknown>) => Promise<unknown>;
type PendingSubmission = { submissionKey: string; files: FileRef[]; staged: boolean };
type SubmissionError = 'invalidFiles' | 'invalidRoles' | 'instructionRequired' | 'secureContextRequired'
  | 'uploadNotReady' | 'receiptUnknown' | 'error';

interface SubmissionProps {
  sessionId: string;
  getInstruction: () => string;
  ordinaryAttachments: boolean;
  ensureSession: (initialTitle?: string) => Promise<string | null>;
  onAccepted: (sessionId: string, messageId: string, instruction: string) => void;
  request: Request;
  disabled?: boolean;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' ? (value as Record<string, unknown>) : undefined;
}

function isRole(value: string): value is Role {
  return ROLES.some((role) => role === value);
}

function validFileSelection(files: File[]): boolean {
  return files.length >= 1 && files.length <= MAX_FILES && files.every((file) => (
    file.size >= 5 && file.size <= MAX_FILE_BYTES && (file.type === 'application/pdf' || /\.pdf$/i.test(file.name))
  ));
}

function hasPdfHeader(bytes: ArrayBuffer): boolean {
  const header = new Uint8Array(bytes, 0, 5);
  return header.every((byte, index) => byte === '%PDF-'.charCodeAt(index));
}

async function sha256(bytes: BufferSource): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

function canonicalName(fileRef: string): string {
  return `review-${fileRef}.pdf`;
}

function toBase64(bytes: Uint8Array): string {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 16384) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 16384));
  }
  return globalThis.btoa(binary);
}

async function stageFile(request: Request, sessionId: string, file: File, fileRef: string): Promise<void> {
  let offset = 0;
  while (offset < file.size) {
    const chunk = new Uint8Array(await file.slice(offset, offset + UPLOAD_CHUNK_BYTES).arrayBuffer());
    const result = asRecord(await request('contract_review.upload', {
      session_id: sessionId,
      fileRef,
      offset,
      size: file.size,
      data: toBase64(chunk),
    }));
    const nextOffset = result?.offset;
    // A replay may acknowledge bytes beyond this chunk from a previous attempt.
    if (
      !result || result.ok === false || result.fileRef !== fileRef ||
      typeof nextOffset !== 'number' || !Number.isSafeInteger(nextOffset) ||
      nextOffset < offset + chunk.length || nextOffset > file.size ||
      result.complete !== (nextOffset === file.size) ||
      ((result.complete || result.filename != null) && result.filename !== canonicalName(fileRef))
    ) {
      throw new Error('Invalid review upload receipt');
    }
    offset = nextOffset;
  }
}

function readPending(storage: Storage, key: string, files: FileRef[]): PendingSubmission {
  const stored = storage.getItem(key);
  if (stored === null) return { submissionKey: generateUuidV4(), files, staged: false };
  const pending = asRecord(JSON.parse(stored));
  const submissionKey = pending?.submissionKey;
  if (
    typeof submissionKey !== 'string' || !/^[\w.-]{16,128}$/.test(submissionKey) || /[^\w.-]/.test(submissionKey) ||
    typeof pending?.staged !== 'boolean' || JSON.stringify(pending.files) !== JSON.stringify(files)
  ) {
    throw new Error('Invalid pending review submission');
  }
  return { submissionKey, files, staged: pending.staged };
}

function uploadNotReady(value: unknown): boolean {
  const result = asRecord(value);
  return result?.code === 'UPLOAD_NOT_READY' || asRecord(result?.payload)?.code === 'UPLOAD_NOT_READY';
}

function acceptedMessageId(value: unknown): string | null {
  const result = asRecord(value);
  if (!result || result.ok === false || result.success === false || result.accepted === false) return null;
  const { messageId, status } = result;
  return typeof messageId === 'string' && messageId.length === 32 && /^[0-9a-f]{32}$/i.test(messageId) &&
    (status === 'accepted' || status === 'queued' || status === 'duplicate') ? messageId : null;
}

export function NativeReviewSubmission({
  sessionId,
  getInstruction,
  ordinaryAttachments,
  ensureSession,
  onAccepted,
  request,
  disabled = false,
}: SubmissionProps) {
  const { t } = useTranslation();
  const panelId = useId();
  const [open, setOpen] = useState(false);
  const [files, setFiles] = useState<File[]>([]);
  const [roles, setRoles] = useState<string[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<SubmissionError | null>(null);
  const busy = useRef(false);
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  function chooseFiles(event: ChangeEvent<HTMLInputElement>) {
    const selected = Array.from(event.currentTarget.files ?? []);
    event.currentTarget.value = '';
    const valid = validFileSelection(selected);
    setFiles(valid ? selected : []);
    setRoles(valid ? selected.map(() => (selected.length === 1 ? 'contract' : '')) : []);
    setError(valid ? null : 'invalidFiles');
  }

  async function submit() {
    if (!open || busy.current || disabled || ordinaryAttachments) return;
    const instruction = getInstruction();
    if (!instruction.trim()) return setError('instructionRequired');
    if (!validFileSelection(files)) return setError('invalidFiles');
    if (!roles.every(isRole) || roles.filter((role) => role === 'contract').length !== 1) {
      return setError('invalidRoles');
    }
    if (!globalThis.crypto?.subtle) return setError('secureContextRequired');

    busy.current = true;
    setSubmitting(true);
    setError(null);
    let actualSessionId: string | null = null;
    let inFlightKey: string | undefined;
    let messageId: string | null = null;
    let failure: SubmissionError = 'error';
    try {
      const refs: FileRef[] = [];
      for (const [index, file] of files.entries()) {
        const bytes = await file.arrayBuffer();
        if (!hasPdfHeader(bytes)) {
          failure = 'invalidFiles';
          throw new Error('Invalid review PDF header');
        }
        refs.push({ fileRef: await sha256(bytes), role: roles[index] });
      }
      const fingerprint = await sha256(new TextEncoder().encode(JSON.stringify([instruction, refs])));
      // Don't create a session if the user left this composer during hashing.
      if (!mounted.current) return;
      actualSessionId = sessionId === 'new' ? await ensureSession(t('contractReview.title')) : sessionId;
      if (!actualSessionId || actualSessionId === 'new' || !actualSessionId.trim()) {
        throw new Error('Review session unavailable');
      }
      const key = `jiuwenswarm:contract-review:pending:v1:${encodeURIComponent(actualSessionId)}:${fingerprint}`;
      if (inFlightDrafts.has(key)) return;
      inFlightDrafts.add(key);
      inFlightKey = key;
      const storage = window.localStorage;
      const pending = readPending(storage, key, refs);
      const save = () => storage.setItem(key, JSON.stringify(pending));
      // Freeze the key before staging. Only digests, roles and upload state are stored.
      save();
      if (!pending.staged) {
        for (const [index, file] of files.entries()) {
          await stageFile(request, actualSessionId, file, refs[index].fileRef);
        }
        pending.staged = true;
        save();
      }

      failure = 'receiptUnknown';
      try {
        const receipt = await request('chat.send', {
          session_id: actualSessionId,
          content: instruction,
          contract_review: {
            submissionKey: pending.submissionKey,
            files: refs.map((ref) => ({ ...ref, filename: canonicalName(ref.fileRef) })),
          },
        });
        if (uploadNotReady(receipt)) throw receipt;
        messageId = acceptedMessageId(receipt);
        if (!messageId) throw new Error('Invalid review submission receipt');
      } catch (err) {
        if (uploadNotReady(err)) {
          pending.staged = false;
          save();
          failure = 'uploadNotReady';
        }
        throw err;
      }

      try {
        storage.removeItem(key);
      } catch {
        // A local cleanup failure does not invalidate the server's receipt.
      }
      if (mounted.current) {
        setFiles([]);
        setRoles([]);
        setOpen(false);
      }
    } catch {
      if (mounted.current) {
        setError(failure);
      } else if (sessionId === 'new' && actualSessionId) {
        // Promotion of a new conversation can replace the welcome composer mid-submit.
        toast.open({ content: t(errorKey(failure)), variant: 'error', testId: 'contract-review-submit-error-toast' });
      }
    } finally {
      if (inFlightKey) inFlightDrafts.delete(inFlightKey);
      busy.current = false;
      if (mounted.current) setSubmitting(false);
    }
    if (actualSessionId && messageId) onAccepted(actualSessionId, messageId, instruction);
  }

  const fileInputRef = useRef<HTMLInputElement>(null);

  return (
    <div className="relative shrink-0" data-testid="contract-review-composer">
      <Button
        size="sm"
        variant="quiet"
        data-testid="contract-review-submit-toggle"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        disabled={disabled || submitting}
        onClick={() => setOpen(!open)}
      >
        {t('contractReview.title')}
      </Button>
      {open && (
        <div
          id={panelId}
          data-testid="contract-review-submission-panel"
          className="chat-mode-select__menu absolute bottom-full right-0 z-40 mb-2 max-h-[55vh] w-80 max-w-[75vw] space-y-2"
          onDragOver={(event) => event.stopPropagation()}
          onDrop={(event) => event.stopPropagation()}
        >
          <p className="text-xs text-text-muted" data-testid="contract-review-file-hint">
            {t('contractReview.submission.fileHint')}
          </p>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept=".pdf,application/pdf"
            hidden
            aria-label={t('contractReview.submission.chooseFiles')}
            data-testid="contract-review-file-input"
            disabled={disabled || submitting}
            onChange={chooseFiles}
          />
          <Button
            size="sm"
            className="w-full"
            data-testid="contract-review-pick-files"
            disabled={disabled || submitting}
            onClick={() => fileInputRef.current?.click()}
          >
            {t('contractReview.submission.chooseFiles')}
          </Button>
          {files.map((file, index) => (
            <label key={index} className="flex items-center justify-between gap-2 text-xs text-text">
              <span className="min-w-0 truncate" title={file.name}>{file.name}</span>
              <select
                className="rounded border border-[var(--color-border-default)] bg-[var(--color-surface-card)] p-1"
                aria-label={t('contractReview.submission.fileRole', { name: file.name })}
                data-testid={`contract-review-file-role-${index}`}
                value={roles[index]}
                disabled={disabled || submitting}
                onChange={(event) => {
                  const value = event.currentTarget.value;
                  setRoles((current) => current.map((role, i) => (i === index ? value : role)));
                  setError(null);
                }}
              >
                <option value="" disabled>{t('contractReview.submission.chooseRole')}</option>
                {ROLES.map((role) => <option key={role} value={role}>{t(`contractReview.submission.roles.${role}`)}</option>)}
              </select>
            </label>
          ))}
          {(ordinaryAttachments || error) && (
            <p role="alert" className="chat-input-task-feedback" data-testid="contract-review-submit-alert">
              {ordinaryAttachments
                ? t('contractReview.submission.ordinaryAttachments')
                : error && t(errorKey(error))}
            </p>
          )}
          <Button
            variant="primary"
            size="sm"
            data-testid="contract-review-submit"
            disabled={disabled || ordinaryAttachments}
            loading={submitting}
            onClick={() => void submit()}
          >
            {submitting ? t('contractReview.submission.sending') : t('contractReview.submission.send')}
          </Button>
        </div>
      )}
    </div>
  );
}

function errorKey(error: SubmissionError): string {
  return error === 'error' ? 'contractReview.error' : `contractReview.submission.${error}`;
}
