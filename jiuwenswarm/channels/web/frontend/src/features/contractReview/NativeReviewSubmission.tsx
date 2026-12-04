import { useId, useLayoutEffect, useRef, useState, type ChangeEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { toast } from '../../components/ui/Toast/toastStore';
import {
  ReviewPdfError,
  isReviewMaterialRole,
  reviewMaterialRoles as ROLES,
  reviewPdfFingerprint,
  reviewPdfRef,
  submitReviewPdfs,
  validReviewPdfSelection,
  type ReviewFileRef,
  type ReviewPdfErrorCode,
  type ReviewRequest,
} from './contractReviewPdf';

const MAX_FILES = 8;
type SubmissionError = ReviewPdfErrorCode | 'invalidRoles' | 'instructionRequired';

interface SubmissionProps {
  sessionId: string;
  getInstruction: () => string;
  ordinaryAttachments: boolean;
  ensureSession: (initialTitle?: string) => Promise<string | null>;
  onAccepted: (sessionId: string, messageId: string, instruction: string) => void;
  request: ReviewRequest;
  disabled?: boolean;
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
    const valid = validReviewPdfSelection(selected, MAX_FILES);
    setFiles(valid ? selected : []);
    setRoles(valid ? selected.map(() => (selected.length === 1 ? 'contract' : '')) : []);
    setError(valid ? null : 'invalidFiles');
  }

  async function submit() {
    if (!open || busy.current || disabled || ordinaryAttachments) return;
    const instruction = getInstruction();
    if (!instruction.trim()) return setError('instructionRequired');
    if (!validReviewPdfSelection(files, MAX_FILES)) return setError('invalidFiles');
    if (!roles.every(isReviewMaterialRole) || roles.filter((role) => role === 'contract').length !== 1) {
      return setError('invalidRoles');
    }

    busy.current = true;
    setSubmitting(true);
    setError(null);
    let actualSessionId: string | null = null;
    let messageId: string | null = null;
    try {
      const refs: ReviewFileRef[] = [];
      for (const [index, file] of files.entries()) {
        refs.push(await reviewPdfRef(file, roles[index]));
      }
      const fingerprint = await reviewPdfFingerprint(instruction, refs);
      // Don't create a session if the user left this composer during hashing.
      if (!mounted.current) return;
      const targetSession = sessionId === 'new' ? await ensureSession(t('contractReview.title')) : sessionId;
      if (!targetSession || targetSession === 'new' || !targetSession.trim()) {
        throw new Error('Review session unavailable');
      }
      actualSessionId = targetSession;
      messageId = await submitReviewPdfs({
        sessionId: targetSession,
        fingerprint,
        files,
        refs,
        request,
        send: (submissionKey, stagedFiles) => request('chat.send', {
          session_id: targetSession,
          content: instruction,
          contract_review: { submissionKey, files: stagedFiles },
        }),
      });
      if (messageId && mounted.current) {
        setFiles([]);
        setRoles([]);
        setOpen(false);
      }
    } catch (error) {
      const failure = error instanceof ReviewPdfError ? error.code : 'error';
      if (mounted.current) {
        setError(failure);
      } else if (sessionId === 'new' && actualSessionId) {
        // Promotion of a new conversation can replace the welcome composer mid-submit.
        toast.open({ content: t(errorKey(failure)), variant: 'error', testId: 'contract-review-submit-error-toast' });
      }
    } finally {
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
