import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { Textarea } from '../../components/ui/Textarea/Textarea';
import type { ExecutionRequest } from './contractReviewExecutionModel';
import type { ContractReviewRosterExpert } from './contractReviewRoster';

const copy = 'contractReview.retry';
// The server derives the idempotency key from this scope; the client never supplies one.
const maxReasonLength = 4096;

const accessCodes = new Set([
  'NOT_FOUND', 'FORBIDDEN', 'PERMISSION_DENIED', 'ACCESS_DENIED', 'UNAUTHORIZED', 'AUTH_REQUIRED',
  'GONE', 'TOMBSTONED', 'SESSION_TOMBSTONED', 'CONTEXT_CHANGED', 'WS_DISCONNECTED', 'WS_NOT_READY',
]);

const staleCodes = new Set([
  'CONFLICT', 'RETRY_CONFLICT', 'ATTEMPT_CONFLICT', 'ATTEMPT_STALE', 'STALE_ATTEMPT', 'REVISION_CONFLICT',
  'SELECTION_STALE', 'EDIT_CONFLICT', 'STATE_CONFLICT', 'DELIVERY_STATE_STALE', 'RETRY_NOT_ELIGIBLE',
  'RUN_NOT_RETRYABLE', 'MEMBER_NOT_RETRYABLE', 'ADMISSION_UNCERTAIN', 'EXPERT_GRANT_REVOKED', 'RUN_FROZEN',
]);

export interface RetryScope {
  sessionId: string;
  messageId: string;
  runId: string;
  memberId: string;
  attempt: number;
}

type RetryReceipt = { priorAttempt: number; attempt: number };

type RetryState =
  | { kind: 'idle' | 'sending' | 'failed' | 'conflict' | 'denied' }
  | { kind: 'queued'; priorAttempt: number; attempt: number };

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

function codeOf(value: unknown): string | undefined {
  const result = record(value);
  const codes = [result?.code, record(result?.error)?.code, record(result?.payload)?.code];
  return codes.find((code): code is string => typeof code === 'string');
}

function accessDenied(value: unknown): boolean {
  const code = codeOf(value);
  const status = record(value)?.status;
  return (code !== undefined && accessCodes.has(code)) ||
    status === 401 || status === 403 || status === 404 || status === 410 ||
    status === 'permission_denied' || status === 'tombstoned';
}

function staleState(value: unknown): boolean {
  const code = codeOf(value);
  return code !== undefined && staleCodes.has(code);
}

/**
 * The retry scope is the exact failed attempt the roster currently reports. A member that is not
 * a delivery failure, a missing authorized retryable flag, or an unusable attempt number keeps the
 * action hidden rather than guessing a prior attempt.
 */
export function readRetryScope(sessionId: string, expert: ContractReviewRosterExpert): RetryScope | null {
  const activity = expert.activity;
  if (!activity || activity.retryable !== true || activity.memberState !== 'deliveryFailed') return null;
  const { attempt } = activity;
  if (typeof attempt !== 'number' || !Number.isSafeInteger(attempt)) return null;
  if (attempt < 1 || attempt >= 0x7fffffff) return null;
  return {
    sessionId,
    messageId: expert.messageId,
    runId: expert.runId,
    memberId: expert.memberId,
    attempt,
  };
}

/**
 * Only a reply that proves the whole requested scope, the prior attempt and the next single
 * attempt may render. Anything else is treated as unconfirmed.
 */
function readRetryReceipt(value: unknown, scope: RetryScope): RetryReceipt | null {
  const receipt = record(value);
  if (!receipt || receipt.ok === false || receipt.success === false ||
      receipt.redacted === true || receipt.error != null) return null;
  const { messageId, runId, memberId, priorAttempt, attempt } = receipt;
  if (messageId !== scope.messageId || runId !== scope.runId || memberId !== scope.memberId) return null;
  if (priorAttempt !== scope.attempt) return null;
  if (typeof attempt !== 'number' || !Number.isSafeInteger(attempt)) return null;
  return attempt === scope.attempt + 1 ? { priorAttempt: scope.attempt, attempt } : null;
}

export function ContractReviewMemberRetry({ sessionId, expert, request }: {
  sessionId: string;
  expert: ContractReviewRosterExpert;
  request: ExecutionRequest;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const [state, setState] = useState<RetryState>({ kind: 'idle' });
  const busy = useRef(false);
  const generation = useRef(0);
  const mounted = useRef(true);
  const source = useRef(request);
  const scope = readRetryScope(sessionId, expert);

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  // A new request identity is a different authorization: no reply for the old one may render.
  useLayoutEffect(() => {
    if (source.current === request) return;
    source.current = request;
    generation.current += 1;
    busy.current = false;
    setOpen(false);
    setReason('');
    setState({ kind: 'idle' });
  }, [request]);

  if (!scope || state.kind === 'denied') return null;
  const queued = state.kind === 'queued';
  const sending = state.kind === 'sending';
  const blocked = state.kind === 'conflict';
  const explanation = reason.trim();
  const canSubmit = explanation.length > 0 && explanation.length <= maxReasonLength &&
    !queued && !sending && !blocked;

  function toggle() {
    if (busy.current || queued) return;
    if (open) {
      setOpen(false);
      return;
    }
    // Every retry is an explicit submit; reopening drops an old reply instead of replaying it.
    setState({ kind: 'idle' });
    setOpen(true);
  }

  async function submit() {
    if (!scope || busy.current || queued || sending || blocked) return;
    const text = reason.trim();
    if (!text || text.length > maxReasonLength) return;
    busy.current = true;
    const token = generation.current + 1;
    generation.current = token;
    const isCurrent = () => mounted.current && generation.current === token;
    const target = scope;
    setState({ kind: 'sending' });
    try {
      const value = await request('contract_review.retry', {
        session_id: target.sessionId,
        messageId: target.messageId,
        runId: target.runId,
        memberId: target.memberId,
        attempt: target.attempt,
        reason: text,
      });
      if (!isCurrent()) return;
      if (accessDenied(value)) {
        setState({ kind: 'denied' });
        return;
      }
      if (staleState(value)) {
        setState({ kind: 'conflict' });
        return;
      }
      const receipt = readRetryReceipt(value, target);
      if (!receipt) {
        setState({ kind: 'failed' });
        return;
      }
      // A retry receipt only proves the new attempt is queued; it is never an admit receipt.
      setState({ kind: 'queued', priorAttempt: receipt.priorAttempt, attempt: receipt.attempt });
    } catch (error) {
      if (!isCurrent()) return;
      if (accessDenied(error)) {
        setState({ kind: 'denied' });
        return;
      }
      if (staleState(error)) {
        setState({ kind: 'conflict' });
        return;
      }
      // The write may have been accepted; keep the reason so a resubmit stays idempotent.
      setState({ kind: 'failed' });
    } finally {
      if (mounted.current && generation.current === token) busy.current = false;
    }
  }

  return (
    <div className="space-y-1 border-t border-border pt-2" data-testid="contract-review-retry">
      {queued ? (
        <div role="status" className="space-y-1" data-testid="contract-review-retry-receipt">
          <p>{t(`${copy}.receipt`, { attempt: state.attempt, priorAttempt: state.priorAttempt })}</p>
          <p className="text-xs text-text-muted">{t(`${copy}.queuedNote`)}</p>
        </div>
      ) : (
        <Button
          size="sm"
          variant="quiet"
          aria-expanded={open}
          disabled={sending}
          data-testid="contract-review-open-retry"
          onClick={toggle}
        >
          {t(`${copy}.${open ? 'close' : 'open'}`, { attempt: scope.attempt })}
        </Button>
      )}
      {open && !queued && (
        <form
          className="space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <p className="text-xs text-text-muted">{t(`${copy}.hint`, { attempt: scope.attempt })}</p>
          <label className="flex flex-col gap-1">
            {t(`${copy}.reason`)}
            <Textarea
              required
              rows={3}
              maxLength={maxReasonLength}
              value={reason}
              disabled={sending}
              data-testid="contract-review-retry-reason"
              onChange={(value) => {
                if (!busy.current) setReason(value);
              }}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <Button
              type="submit"
              size="sm"
              variant="primary"
              loading={sending}
              disabled={!canSubmit}
              data-testid="contract-review-confirm-retry"
            >
              {t(`${copy}.${sending ? 'submitting' : 'submit'}`)}
            </Button>
            <Button
              size="sm"
              variant="quiet"
              disabled={sending}
              onClick={() => {
                if (!busy.current) setOpen(false);
              }}
            >
              {t('contractReview.edit.cancel')}
            </Button>
          </div>
          {blocked && (
            <p role="alert" className="text-warn" data-testid="contract-review-retry-error">
              {t(`${copy}.conflict`)}
            </p>
          )}
          {state.kind === 'failed' && (
            <p role="alert" className="text-danger" data-testid="contract-review-retry-error">
              {t(`${copy}.failed`)}
            </p>
          )}
        </form>
      )}
    </div>
  );
}
