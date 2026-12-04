import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';

type ReviewRequest = (method: string, params: Record<string, unknown>) => Promise<unknown>;

interface TimelineProps {
  sessionId?: string | null;
  connected: boolean;
  request: ReviewRequest;
}

interface PlanRef {
  messageId: string;
  planId: string;
  rev: number;
}

interface ReviewMember {
  specialty: string;
  selectedExpert: string | null;
  requiredByPolicy: boolean;
  reason: string | null;
  evidence: { page: number | null; quote: string }[];
}

interface ReviewPlan {
  digest: string | null;
  instruction: string;
  members: ReviewMember[];
}

type CardState =
  | { kind: 'closed' | 'loading' | 'conflict' | 'error' }
  | { kind: 'open'; plan: ReviewPlan; confirmable: boolean; pending?: boolean; failed?: boolean }
  | { kind: 'accepted'; plan: ReviewPlan; runId: string };

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' ? (value as Record<string, unknown>) : undefined;
}

function nonBlank(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

function readSnapshot(value: unknown) {
  const snapshot = record(value);
  const refs = new Map<string, PlanRef>();
  if (Array.isArray(snapshot?.cards)) {
    for (const value of snapshot.cards) {
      const card = record(value);
      const payload = record(card?.payload);
      if (card?.kind !== 'card' || !payload) continue;
      const { messageId, planId, rev } = payload;
      if (!nonBlank(messageId) || !nonBlank(planId) || typeof rev !== 'number' || !Number.isSafeInteger(rev) || rev < 0) {
        continue;
      }
      const previous = refs.get(messageId);
      if (!previous || rev > previous.rev) refs.set(messageId, { messageId, planId, rev });
    }
  }
  const coordinator = Array.isArray(snapshot?.members)
    ? snapshot.members.map(record).find((member) => member?.kind === 'member' && member.entity_id === 'review-coordinator')
    : undefined;
  const displayName = record(coordinator?.payload)?.displayName;
  return { cards: [...refs.values()], coordinator: nonBlank(displayName) ? displayName : null };
}

function readPlan(plan: Record<string, unknown>): ReviewPlan | null {
  if (!nonBlank(plan.instruction) || !Array.isArray(plan.members)) return null;
  const members: ReviewMember[] = [];
  for (const value of plan.members) {
    const member = record(value);
    if (!member || !nonBlank(member.specialty)) return null;
    const evidence: ReviewMember['evidence'] = [];
    if (Array.isArray(member.evidence)) {
      for (const value of member.evidence) {
        const item = record(value);
        if (item && nonBlank(item.quote)) {
          evidence.push({ page: typeof item.page === 'number' ? item.page : null, quote: item.quote });
        }
      }
    }
    members.push({
      specialty: member.specialty,
      selectedExpert: nonBlank(member.selectedExpert) ? member.selectedExpert : null,
      requiredByPolicy: member.requiredByPolicy !== false,
      reason: nonBlank(member.reason) ? member.reason : null,
      evidence,
    });
  }
  return { instruction: plan.instruction, digest: typeof plan.digest === 'string' ? plan.digest : null, members };
}

function isAccessError(code: unknown): boolean {
  return code === 'NOT_FOUND' || code === 'FORBIDDEN' || code === 'PERMISSION_DENIED' || code === 'UNAUTHORIZED';
}

function isConflict(code: unknown): boolean {
  return (
    code === 'CONFLICT' ||
    code === 'PLAN_CONFLICT' ||
    code === 'REVISION_CONFLICT' ||
    code === 'SELECTION_STALE'
  );
}

export function ContractReviewTimeline({ sessionId, connected, request }: TimelineProps) {
  if (!connected || !sessionId) return null;
  return <SessionReviewTimeline key={sessionId} sessionId={sessionId} request={request} />;
}

function SessionReviewTimeline({ sessionId, request }: { sessionId: string; request: ReviewRequest }) {
  const { t } = useTranslation();
  const [snapshot, setSnapshot] = useState<ReturnType<typeof readSnapshot> | null>(null);

  useEffect(() => {
    let current = true;
    async function loadSnapshot() {
      try {
        const value = await request('contract_review.snapshot', { session_id: sessionId });
        if (current) setSnapshot(readSnapshot(value));
      } catch {
        if (current) setSnapshot(null);
      }
    }
    void loadSnapshot();
    return () => {
      current = false;
    };
  }, [request, sessionId]);

  if (!snapshot?.cards.length) return null;
  return (
    <section className="my-3 space-y-2" aria-label={t('contractReview.title')} data-testid="contract-review-timeline">
      {snapshot.coordinator && <p className="text-sm font-semibold text-text">{snapshot.coordinator}</p>}
      {snapshot.cards.map((card) => (
        <ReviewCard
          key={JSON.stringify([card.messageId, card.planId, card.rev])}
          card={card}
          sessionId={sessionId}
          request={request}
          onRemove={() => setSnapshot((current) => current && {
            ...current,
            cards: current.cards.filter((item) => item !== card),
          })}
        />
      ))}
    </section>
  );
}

const specialtyKeys = new Map([
  ['legal', 'contractReview.specialty.legal'],
  ['finance', 'contractReview.specialty.finance'],
  ['structure', 'contractReview.specialty.structure'],
  ['cost', 'contractReview.specialty.cost'],
  ['construction-management', 'contractReview.specialty.construction-management'],
]);

function ReviewCard({ card, sessionId, request, onRemove }: {
  card: PlanRef;
  sessionId: string;
  request: ReviewRequest;
  onRemove: () => void;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<CardState>({ kind: 'closed' });
  const busy = useRef(false);
  const { messageId, planId, rev } = card;
  const plan = state.kind === 'open' || state.kind === 'accepted' ? state.plan : null;
  const digest = plan?.digest;
  const validDigest = typeof digest === 'string' && digest.length === 64 && /^[0-9a-f]{64}$/.test(digest);
  const missingSpecialist = plan && (!plan.members.length || plan.members.some(
    (member) => member.requiredByPolicy && !member.selectedExpert,
  ));

  async function openPlan() {
    if (busy.current || plan) return;
    busy.current = true;
    setState({ kind: 'loading' });
    try {
      const result = record(await request('contract_review.status', { session_id: sessionId, messageId }));
      const details = record(result?.plan);
      if (result?.messageId !== messageId || !details || details.planId !== planId || details.rev !== rev) {
        setState({ kind: 'conflict' });
        return;
      }
      const shownPlan = readPlan(details);
      if (!shownPlan) {
        setState({ kind: 'error' });
      } else if (nonBlank(result.runId)) {
        setState({ kind: 'accepted', plan: shownPlan, runId: result.runId });
      } else {
        setState({ kind: 'open', plan: shownPlan, confirmable: result.status === 'plan_ready' });
      }
    } catch (error) {
      const code = record(error)?.code;
      if (isAccessError(code)) onRemove();
      else setState({ kind: isConflict(code) ? 'conflict' : 'error' });
    } finally {
      busy.current = false;
    }
  }

  async function confirmPlan() {
    if (busy.current || state.kind !== 'open' || !state.confirmable || !validDigest || missingSpecialist) return;
    busy.current = true;
    setState({ ...state, pending: true, failed: false });
    try {
      const result = record(await request('contract_review.confirm', { session_id: sessionId, messageId, planId, rev, digest }));
      if (result?.messageId === messageId && nonBlank(result.runId)) {
        setState({ kind: 'accepted', plan: state.plan, runId: result.runId });
      } else {
        setState({ ...state, pending: false, failed: true });
      }
    } catch (error) {
      const code = record(error)?.code;
      if (isAccessError(code)) onRemove();
      else if (isConflict(code)) setState({ kind: 'conflict' });
      else setState({ ...state, pending: false, failed: true });
    } finally {
      busy.current = false;
    }
  }

  return (
    <article
      className="space-y-3 break-words rounded-lg border border-border bg-card p-3 text-sm text-card-foreground"
      data-testid="contract-review-card"
      data-variant={messageId}
    >
      <p className="text-text-muted" data-testid="contract-review-revision">
        {t('contractReview.revision', { rev })}
      </p>
      <Button
        size="sm"
        loading={state.kind === 'loading'}
        disabled={Boolean(plan)}
        aria-expanded={Boolean(plan)}
        data-testid={`contract-review-open-${messageId}`}
        onClick={() => void openPlan()}
      >
        {t('contractReview.open')}
      </Button>
      {plan && (
        <div className="space-y-3" data-testid="contract-review-plan">
          <div>
            <h3 className="font-semibold" data-testid="contract-review-instruction-label">{t('contractReview.instruction')}</h3>
            <p className="whitespace-pre-wrap">{plan.instruction}</p>
          </div>
          <div>
            <h3 className="font-semibold" data-testid="contract-review-specialists-label">{t('contractReview.specialists')}</h3>
            <ul className="space-y-2" data-testid="contract-review-specialists">
              {plan.members.map((member) => {
                const specialtyKey = specialtyKeys.get(member.specialty);
                const specialty = specialtyKey ? t(specialtyKey) : member.specialty;
                return (
                  <li key={member.specialty} data-testid="contract-review-specialist" data-variant={member.specialty}>
                    <p className="font-medium">{specialty}: {member.selectedExpert ?? t('contractReview.unassigned')}</p>
                    {member.reason && <p className="whitespace-pre-wrap text-text-muted">{member.reason}</p>}
                    {member.evidence.map(({ page, quote }, index) => (
                      <blockquote key={index} className="mt-1 border-l-2 border-border pl-2 text-text-muted">
                        {page !== null && <p>{t('contractReview.page', { page })}</p>}
                        <p className="whitespace-pre-wrap">{quote}</p>
                      </blockquote>
                    ))}
                  </li>
                );
              })}
            </ul>
          </div>
        </div>
      )}
      {state.kind === 'open' && (missingSpecialist || !validDigest || !state.confirmable) && (
        <p className="text-warn" role="status" data-testid="contract-review-blocked">
          {missingSpecialist ? t('contractReview.missingSpecialist') : t('contractReview.invalidPlan')}
        </p>
      )}
      {state.kind === 'open' && state.confirmable && validDigest && !missingSpecialist && (
        <Button
          variant="primary"
          size="sm"
          loading={state.pending}
          data-testid={`contract-review-confirm-${messageId}`}
          onClick={() => void confirmPlan()}
        >
          {t('contractReview.confirm')}
        </Button>
      )}
      {state.kind === 'accepted' && (
        <p role="status" data-testid="contract-review-run">{t('contractReview.accepted', { runId: state.runId })}</p>
      )}
      {(state.kind === 'conflict' || state.kind === 'error' || (state.kind === 'open' && state.failed)) && (
        <p className="text-danger" role="alert" data-testid="contract-review-error">
          {state.kind === 'conflict' ? t('contractReview.conflict') : t('contractReview.error')}
        </p>
      )}
    </article>
  );
}
