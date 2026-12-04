import { generateUuidV4 } from '../../utils/uuid';

export const reviewMaterialRoles = ['contract', 'bill-of-quantities', 'drawing', 'schedule'] as const;
const maxFileBytes = 32 * 1024 * 1024;
const chunkBytes = 512 * 1024;
const inFlightDrafts = new Set<string>();

export type ReviewMaterialRole = (typeof reviewMaterialRoles)[number];
export type ReviewFileRef = { fileRef: string; role: ReviewMaterialRole };
export type ReviewRequest = (method: string, params: Record<string, unknown>) => Promise<unknown>;
export type ReviewPdfErrorCode = 'invalidFiles' | 'secureContextRequired' | 'uploadNotReady' | 'receiptUnknown' | 'error';

type PendingSubmission = { submissionKey: string; files: ReviewFileRef[]; staged: boolean };

export class ReviewPdfError extends Error {
  constructor(readonly code: ReviewPdfErrorCode) {
    super(code);
  }
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' ? (value as Record<string, unknown>) : undefined;
}

export function isReviewMaterialRole(value: unknown): value is ReviewMaterialRole {
  return reviewMaterialRoles.some((role) => role === value);
}

export function validReviewPdfSelection(files: File[], maxFiles: number): boolean {
  return files.length >= 1 && files.length <= maxFiles && files.every((file) => (
    file.size >= 5 && file.size <= maxFileBytes && (file.type === 'application/pdf' || /\.pdf$/i.test(file.name))
  ));
}

async function sha256(bytes: BufferSource): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

export async function reviewPdfRef(file: File, role: ReviewMaterialRole): Promise<ReviewFileRef> {
  if (!globalThis.crypto?.subtle) throw new ReviewPdfError('secureContextRequired');
  const bytes = await file.arrayBuffer();
  if (bytes.byteLength < 5 || !new Uint8Array(bytes, 0, 5).every((byte, i) => byte === '%PDF-'.charCodeAt(i))) {
    throw new ReviewPdfError('invalidFiles');
  }
  return { fileRef: await sha256(bytes), role };
}

export function reviewPdfFingerprint(identity: unknown, refs: ReviewFileRef[]): Promise<string> {
  return sha256(new TextEncoder().encode(JSON.stringify([identity, refs])));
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

async function stageFile(
  request: ReviewRequest,
  sessionId: string,
  file: File,
  fileRef: string,
  isCurrent: () => boolean,
): Promise<boolean> {
  let offset = 0;
  while (offset < file.size && isCurrent()) {
    const chunk = new Uint8Array(await file.slice(offset, offset + chunkBytes).arrayBuffer());
    if (!isCurrent()) return false;
    const result = record(await request('contract_review.upload', {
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
  return offset === file.size;
}

function readPending(storage: Storage, key: string, files: ReviewFileRef[]): PendingSubmission {
  const stored = storage.getItem(key);
  if (stored === null) return { submissionKey: generateUuidV4(), files, staged: false };
  const pending = record(JSON.parse(stored));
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
  const result = record(value);
  return result?.code === 'UPLOAD_NOT_READY' || record(result?.payload)?.code === 'UPLOAD_NOT_READY';
}

function acceptedMessageId(value: unknown): string | null {
  const result = record(value);
  if (!result || result.ok === false || result.success === false || result.accepted === false) return null;
  const { messageId, status } = result;
  return typeof messageId === 'string' && messageId.length === 32 && /^[0-9a-f]{32}$/i.test(messageId) &&
    (status === 'accepted' || status === 'queued' || status === 'duplicate') ? messageId : null;
}

type StagedFiles = (ReviewFileRef & { filename: string })[];
type SendStaged = (submissionKey: string, files: StagedFiles) => Promise<unknown>;

export async function submitReviewPdfs({
  sessionId, fingerprint, files, refs, request, send, isCurrent = () => true,
}: {
  sessionId: string;
  fingerprint: string;
  files: File[];
  refs: ReviewFileRef[];
  request: ReviewRequest;
  send: SendStaged;
  isCurrent?: () => boolean;
}): Promise<string | null> {
  const key = `jiuwenswarm:contract-review:pending:v1:${encodeURIComponent(sessionId)}:${fingerprint}`;
  if (!isCurrent() || inFlightDrafts.has(key)) return null;
  inFlightDrafts.add(key);
  try {
    const storage = window.localStorage;
    const pending = readPending(storage, key, refs);
    const save = () => storage.setItem(key, JSON.stringify(pending));
    // Freeze the key before staging. Only digests, roles and upload state are stored.
    save();
    if (!pending.staged) {
      for (const [index, file] of files.entries()) {
        if (!(await stageFile(request, sessionId, file, refs[index].fileRef, isCurrent))) return null;
      }
      pending.staged = true;
      save();
    }
    if (!isCurrent()) return null;

    let messageId: string | null;
    try {
      const receipt = await send(pending.submissionKey, refs.map((ref) => ({ ...ref, filename: canonicalName(ref.fileRef) })));
      if (uploadNotReady(receipt)) throw receipt;
      messageId = acceptedMessageId(receipt);
      if (!messageId) throw new ReviewPdfError('receiptUnknown');
    } catch (error) {
      if (uploadNotReady(error)) {
        pending.staged = false;
        save();
        throw new ReviewPdfError('uploadNotReady');
      }
      throw new ReviewPdfError('receiptUnknown');
    }

    try {
      storage.removeItem(key);
    } catch {
      // A local cleanup failure does not invalidate the server's receipt.
    }
    return messageId;
  } finally {
    inFlightDrafts.delete(key);
  }
}
