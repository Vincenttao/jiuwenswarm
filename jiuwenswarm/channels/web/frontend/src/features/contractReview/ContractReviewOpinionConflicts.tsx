import { useId, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { Textarea } from '../../components/ui/Textarea/Textarea';
import type { ExecutionRequest } from './contractReviewExecutionModel';
import type { ContractReviewRosterExpert } from './contractReviewRoster';
import { accessDenied, readOpinion, redacted, ReviewFindings } from './ContractReviewReport';

const copy = 'contractReview.conflicts';
// The server derives the idempotency key from the review scope and digest; the client never sends one.
const maxReasonLength = 4096;
// Recheck the proposal on the accepted opinion cadence: a revoked grant must not linger.
const refreshMs = 1500;
const digestPattern = /^[0-9a-f]{64}$/;
const decisions: ResolutionDecision[] = ['adopt', 'restore'];

const staleCodes = new Set([
  'CONFLICT', 'REVISION_CONFLICT', 'OPINION_CONFLICT', 'RESOLUTION_CONFLICT', 'ATTEMPT_CONFLICT',
  'ATTEMPT_STALE', 'STALE_ATTEMPT', 'OPINION_STALE', 'RESOLUTION_STALE', 'STATE_CONFLICT', 'RUN_FROZEN',
]);

export interface OpinionConflictsScope {
  sessionId: string;
  messageId: string;
  runId: string;
  memberId: string;
  attempt: number;
}

type AcceptedOpinion = NonNullable<ReturnType<typeof readOpinion>>;
type ConflictOpinion = AcceptedOpinion & { digest: string };
type ResolutionScope = Pick<OpinionConflictsScope, 'messageId' | 'runId' | 'memberId' | 'attempt'>;

interface ConflictsView {
  currentRevision: number;
  accepted: AcceptedOpinion;
  conflicts: ConflictOpinion[];
}

type ReadState =
  | { kind: 'idle' | 'loading' | 'unavailable' | 'denied' | 'stale' }
  | ({ kind: 'ready' } & ConflictsView);

type ResolutionDecision = 'adopt' | 'restore';

interface ConflictChoice {
  digest: string;
  decision: ResolutionDecision;
  // The exact revision the decision was staged at; no refresh may retarget it.
  revision: number;
}

type WriteState =
  | { kind: 'idle' | 'sending' | 'failed' }
  | { kind: 'resolved'; revision: number };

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

function staleState(value: unknown): boolean {
  const code = codeOf(value);
  return (code !== undefined && staleCodes.has(code)) || record(value)?.status === 409;
}

function positiveInt32(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 && value <= 0x7fffffff;
}

/**
 * The conflict reader is offered only while the owner has to reconcile two signed opinions: the
 * roster reports the pending owner review for this exact attempt and the opinion is unverified.
 */
export function readConflictsScope(sessionId: string, expert: ContractReviewRosterExpert): OpinionConflictsScope | null {
  const { activity } = expert;
  if (!activity || activity.memberState !== 'pendingReview') return null;
  if (activity.opinion?.state !== 'PENDING_REVIEW') return null;
  const { attempt } = activity;
  if (!positiveInt32(attempt)) return null;
  return { sessionId, messageId: expert.messageId, runId: expert.runId, memberId: expert.memberId, attempt };
}

/**
 * Only a reply that proves the whole requested scope, the accepted revision and one distinct
 * signed conflict per digest may render. Anything else is treated as unreadable.
 */
function readConflicts(value: unknown, scope: ResolutionScope): ConflictsView | undefined {
  const reply = record(value);
  if (!reply || reply.ok === false || reply.error != null || redacted(reply)) return undefined;
  if (reply.messageId !== scope.messageId || reply.runId !== scope.runId) return undefined;
  const view = record(reply.view);
  if (!view || redacted(view)) return undefined;
  if (view.runId !== scope.runId || view.memberId !== scope.memberId || view.attempt !== scope.attempt) return undefined;
  const { currentRevision } = view;
  if (!positiveInt32(currentRevision)) return undefined;
  const accepted = readOpinion(view.accepted);
  // The accepted opinion must be this member's artifact at the revision the owner is reviewing.
  if (!accepted || accepted.member !== scope.memberId ||
      accepted.attempt !== scope.attempt || accepted.revision !== currentRevision) return undefined;
  if (!Array.isArray(view.conflicts)) return undefined;
  const conflicts: ConflictOpinion[] = [];
  const digests = new Set<string>();
  for (const raw of view.conflicts) {
    const digest = record(raw)?.digest;
    if (typeof digest !== 'string' || !digestPattern.test(digest) || digests.has(digest)) return undefined;
    const conflict = readOpinion(raw);
    if (!conflict || conflict.member !== scope.memberId || conflict.attempt !== scope.attempt) return undefined;
    digests.add(digest);
    conflicts.push({ ...conflict, digest });
  }
  return { currentRevision, accepted, conflicts };
}

/**
 * A resolution receipt must echo the exact scope, digest, decision and revision the client sent.
 * Adopting advances the opinion and restoring keeps it, so the revision may never move backwards.
 */
function readResolutionReceipt(value: unknown, scope: ResolutionScope, choice: ConflictChoice,
                               expectedRevision: number) {
  const receipt = record(value);
  if (!receipt || receipt.ok === false || receipt.success === false ||
      receipt.redacted === true || receipt.error != null) return undefined;
  const { messageId, runId, memberId, attempt, decision, revision } = receipt;
  if (messageId !== scope.messageId || runId !== scope.runId || memberId !== scope.memberId) return undefined;
  if (attempt !== scope.attempt || receipt.digest !== choice.digest || decision !== choice.decision) return undefined;
  if (receipt.expectedRevision !== expectedRevision) return undefined;
  if (!positiveInt32(revision)) return undefined;
  // The receipt must name the exact revision the decision produces: adopting advances the
  // opinion by one and restoring keeps the reviewed revision. Anything else is not this write.
  const produced = choice.decision === 'adopt' ? expectedRevision + 1 : expectedRevision;
  return revision === produced ? { revision } : undefined;
}

export function ContractReviewOpinionConflicts({ sessionId, expert, request }: {
  sessionId: string;
  expert: ContractReviewRosterExpert;
  request: ExecutionRequest;
}) {
  const scope = readConflictsScope(sessionId, expert);
  return scope ? <ConflictDetails scope={scope} request={request} /> : null;
}

function ConflictDetails({ scope, request }: { scope: OpinionConflictsScope; request: ExecutionRequest }) {
  const { t } = useTranslation();
  const contentId = useId();
  const { sessionId, messageId, runId, memberId, attempt } = scope;
  const [open, setOpen] = useState(false);
  const [read, setRead] = useState<ReadState>({ kind: 'idle' });
  const [choice, setChoice] = useState<ConflictChoice | null>(null);
  const [reason, setReason] = useState('');
  const [write, setWrite] = useState<WriteState>({ kind: 'idle' });
  const [halted, setHalted] = useState(false);
  const generation = useRef(0);
  const committed = useRef(0);
  const mounted = useRef(true);
  const busy = useRef(false);
  const source = useRef(request);
  const refresh = useRef<() => void>(() => {});

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useLayoutEffect(() => {
    refresh.current = () => void load(false);
  });

  // Recheck access while the panel is open; a recorded decision or a lost grant stops the loop.
  useLayoutEffect(() => {
    if (!open || halted || write.kind === 'resolved') return;
    const timer = window.setInterval(() => refresh.current(), refreshMs);
    return () => window.clearInterval(timer);
  }, [halted, open, write.kind]);

  // A new request identity is a different authorization: no reply for the old one may render.
  useLayoutEffect(() => {
    if (source.current === request) return;
    source.current = request;
    generation.current += 1;
    committed.current += 1;
    busy.current = false;
    setOpen(false);
    setRead({ kind: 'idle' });
    setChoice(null);
    setHalted(false);
    setReason('');
    setWrite({ kind: 'idle' });
  }, [request]);

  // The base on screen no longer exists: retire the reply, the staged decision and the draft,
  // and wait for a deliberate reload instead of silently moving to a newer revision.
  function invalidate() {
    setHalted(true);
    setRead({ kind: 'stale' });
    setChoice(null);
    setReason('');
    setWrite({ kind: 'idle' });
  }

  async function load(initial = true) {
    if (busy.current) return;
    const token = generation.current + 1;
    generation.current = token;
    const committedAtStart = committed.current;
    const isCurrent = () => mounted.current && generation.current === token;
    if (initial) {
      setRead({ kind: 'loading' });
      setChoice(null);
      setReason('');
      setWrite({ kind: 'idle' });
    }
    try {
      const value = await request('contract_review.opinion_conflicts', {
        session_id: sessionId, messageId, runId, memberId, attempt,
      });
      if (!isCurrent()) return;
      if (accessDenied(value) || accessDenied(record(value)?.view)) {
        // A denial drops both opinions and stops the loop; another explicit open is required.
        setHalted(true);
        setRead({ kind: 'denied' });
        setChoice(null);
        setReason('');
        setWrite({ kind: 'idle' });
        return;
      }
      const view = readConflicts(value, { messageId, runId, memberId, attempt });
      if (!view) {
        setRead({ kind: 'unavailable' });
        return;
      }
      if (!initial) {
        // A recheck is only evidence for the base the form was read at. A moved revision or a
        // vanished conflict invalidates what the owner staged, so it is never stored quietly.
        const base = read.kind === 'ready' ? read.currentRevision : choice?.revision;
        const staged = choice;
        const moved = base !== undefined && view.currentRevision !== base;
        const gone =
          staged !== null && !view.conflicts.some((conflict) => conflict.digest === staged.digest);
        if (moved || gone) {
          // A write already on its way keeps its own payload and receipt; the poll proves nothing.
          if (busy.current || committed.current !== committedAtStart) return;
          invalidate();
          return;
        }
      }
      setRead({ kind: 'ready', ...view });
    } catch (error) {
      if (!isCurrent()) return;
      if (accessDenied(error)) {
        setHalted(true);
        setRead({ kind: 'denied' });
        setChoice(null);
        setReason('');
        setWrite({ kind: 'idle' });
        return;
      }
      setRead({ kind: 'unavailable' });
    }
  }

  async function submit() {
    if (busy.current || read.kind !== 'ready' || choice === null) return;
    if (write.kind === 'sending' || write.kind === 'resolved') return;
    const text = reason.trim();
    if (!text || text.length > maxReasonLength) return;
    const proposal = choice;
    // The write is only valid for the exact base it was staged at and a still listed conflict.
    if (proposal.revision !== read.currentRevision ||
        !read.conflicts.some((conflict) => conflict.digest === proposal.digest)) {
      invalidate();
      return;
    }
    const expectedRevision = proposal.revision;
    busy.current = true;
    // A poll may land mid-flight; only this exact write may render its receipt.
    const token = committed.current + 1;
    committed.current = token;
    const isCurrent = () => mounted.current && committed.current === token;
    setWrite({ kind: 'sending' });
    try {
      const value = await request('contract_review.resolve_opinion', {
        session_id: sessionId,
        messageId,
        runId,
        memberId,
        attempt,
        expectedRevision,
        digest: proposal.digest,
        decision: proposal.decision,
        reason: text,
      });
      if (!isCurrent()) return;
      if (accessDenied(value) || accessDenied(record(value)?.view)) {
        // Losing the grant clears the proposal and stops the recheck loop.
        setHalted(true);
        setRead({ kind: 'denied' });
        setChoice(null);
        setReason('');
        setWrite({ kind: 'idle' });
        return;
      }
      if (staleState(value)) {
        // The proposal no longer matches this opinion; the owner must reload before deciding.
        setHalted(true);
        setRead({ kind: 'stale' });
        setChoice(null);
        setReason('');
        setWrite({ kind: 'idle' });
        return;
      }
      const receipt = readResolutionReceipt(
        value, { messageId, runId, memberId, attempt }, proposal, expectedRevision,
      );
      if (!receipt) {
        setWrite({ kind: 'failed' });
        return;
      }
      // The receipt only proves the recorded decision and its opinion revision, never a new report.
      setWrite({ kind: 'resolved', revision: receipt.revision });
    } catch (error) {
      if (!isCurrent()) return;
      if (accessDenied(error)) {
        setHalted(true);
        setRead({ kind: 'denied' });
        setChoice(null);
        setReason('');
        setWrite({ kind: 'idle' });
        return;
      }
      if (staleState(error)) {
        setHalted(true);
        setRead({ kind: 'stale' });
        setChoice(null);
        setReason('');
        setWrite({ kind: 'idle' });
        return;
      }
      // The decision may have been recorded; keep the reason and choice so a resubmit keeps
      // retransmitting the exact same payload.
      setWrite({ kind: 'failed' });
    } finally {
      if (mounted.current && committed.current === token) busy.current = false;
    }
  }

  const ready = read.kind === 'ready' ? read : undefined;
  const resolved = write.kind === 'resolved';
  const sending = write.kind === 'sending';
  const explanation = reason.trim();
  const canSubmit = ready !== undefined && choice !== null && explanation.length > 0 &&
    explanation.length <= maxReasonLength && !sending && !resolved;

  function toggle() {
    if (busy.current) return;
    if (open) {
      setOpen(false);
      return;
    }
    // Every open is an explicit read; reopening drops the old reply instead of replaying it.
    setOpen(true);
    setHalted(false);
    void load();
  }

  return (
    <div className="space-y-2 border-t border-border pt-2" data-testid="contract-review-conflicts">
      <Button
        size="sm"
        variant="quiet"
        aria-expanded={open}
        aria-controls={open ? contentId : undefined}
        disabled={sending}
        data-testid="contract-review-open-conflicts"
        onClick={toggle}
      >
        {t(`${copy}.${open ? 'close' : 'open'}`)}
      </Button>
      {open && (
        <section id={contentId} className="space-y-2" aria-label={t(`${copy}.title`)}>
          {(read.kind === 'loading' || read.kind === 'unavailable' || read.kind === 'denied') && (
            <p
              role={read.kind === 'loading' ? 'status' : 'alert'}
              className={read.kind === 'unavailable' ? 'text-danger' : 'text-text-muted'}
              data-testid="contract-review-conflicts-notice"
              data-variant={read.kind}
            >
              {t(`${copy}.${read.kind}`)}
            </p>
          )}
          {read.kind === 'stale' && (
            <div className="space-y-1">
              <p role="alert" className="text-warn" data-testid="contract-review-conflicts-notice" data-variant="stale">
                {t(`${copy}.stale`)}
              </p>
              <Button
                size="sm"
                disabled={sending}
                data-testid="contract-review-reload-conflicts"
                onClick={() => {
                  setHalted(false);
                  void load();
                }}
              >
                {t(`${copy}.reload`)}
              </Button>
            </div>
          )}
          {ready && (
            <>
              <p className="text-text-muted" data-testid="contract-review-conflicts-revision">
                {t(`${copy}.currentRevision`, { revision: ready.currentRevision })}
              </p>
              <div className="space-y-1" data-testid="contract-review-conflicts-accepted">
                <h4 className="font-medium">{t(`${copy}.accepted`)}</h4>
                <p className="text-text-muted">
                  {ready.accepted.expert} · {ready.accepted.member} ·{' '}
                  {t('contractReview.revision', { rev: ready.accepted.revision })}
                </p>
                <ReviewFindings findings={ready.accepted.findings} />
              </div>
              {ready.conflicts.length === 0 ? (
                <p role="status" className="text-text-muted" data-testid="contract-review-conflicts-empty">
                  {t(`${copy}.noConflicts`)}
                </p>
              ) : (
                <>
                  <ul
                    className="space-y-2"
                    aria-label={t(`${copy}.conflicting`)}
                    data-testid="contract-review-conflicts-list"
                  >
                    {ready.conflicts.map((conflict, index) => (
                      <li
                        key={conflict.digest}
                        className="space-y-1 rounded-md border border-border p-2"
                        data-testid="contract-review-conflict"
                        data-variant={conflict.digest}
                      >
                        <h4 className="font-medium">{t(`${copy}.conflicting`)}</h4>
                        <p className="text-text-muted">
                          {conflict.expert} · {conflict.member} ·{' '}
                          {t('contractReview.revision', { rev: conflict.revision })}
                        </p>
                        <p className="break-all text-xs text-text-muted">
                          {t(`${copy}.digest`, { digest: conflict.digest })}
                        </p>
                        <ReviewFindings findings={conflict.findings} />
                        {/* The decision is per conflict. The first keeps the stable action ids;
                            the rest carry their digest so every signed conflict is addressable. */}
                        <div className="flex flex-wrap gap-2">
                          {decisions.map((decision) => (
                            <Button
                              key={decision}
                              size="sm"
                              variant="quiet"
                              aria-pressed={
                                choice !== null && choice.digest === conflict.digest &&
                                choice.decision === decision
                              }
                              disabled={sending || resolved}
                              data-testid={index === 0
                                ? `contract-review-conflict-${decision}`
                                : `contract-review-conflict-${decision}-${conflict.digest}`}
                              onClick={() => {
                                if (busy.current) return;
                                setChoice({
                                  digest: conflict.digest,
                                  decision,
                                  revision: ready.currentRevision,
                                });
                              }}
                            >
                              {t(`${copy}.${decision}`)}
                            </Button>
                          ))}
                        </div>
                      </li>
                    ))}
                  </ul>
                  {resolved ? (
                    <div role="status" className="space-y-1" data-testid="contract-review-resolution-receipt">
                      <p>
                        {t(`${copy}.receipt`, {
                          revision: write.kind === 'resolved' ? write.revision : ready.currentRevision,
                        })}
                      </p>
                      <p className="text-xs text-text-muted">{t(`${copy}.receiptNote`)}</p>
                    </div>
                  ) : (
                    <form
                      className="space-y-2"
                      onSubmit={(event) => {
                        event.preventDefault();
                        void submit();
                      }}
                    >
                      <p className="text-xs text-text-muted">{t(`${copy}.hint`)}</p>
                      <label className="flex flex-col gap-1">
                        {t(`${copy}.reason`)}
                        <Textarea
                          required
                          rows={3}
                          maxLength={maxReasonLength}
                          value={reason}
                          disabled={sending}
                          data-testid="contract-review-resolution-reason"
                          onChange={(value) => {
                            if (!busy.current) setReason(value);
                          }}
                        />
                      </label>
                      <Button
                        type="submit"
                        size="sm"
                        variant="primary"
                        loading={sending}
                        disabled={!canSubmit}
                        data-testid="contract-review-confirm-resolution"
                      >
                        {t(`${copy}.${sending ? 'submitting' : 'submit'}`)}
                      </Button>
                      {write.kind === 'failed' && (
                        <p role="alert" className="text-danger" data-testid="contract-review-resolution-error">
                          {t(`${copy}.failed`)}
                        </p>
                      )}
                    </form>
                  )}
                </>
              )}
            </>
          )}
        </section>
      )}
    </div>
  );
}
