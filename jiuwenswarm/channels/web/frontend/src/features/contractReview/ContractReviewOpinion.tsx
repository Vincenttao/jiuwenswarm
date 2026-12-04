import { useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { ExecutionRequest } from './contractReviewExecutionModel';
import { accessDenied, readOpinion, redacted, ReviewFindings } from './ContractReviewReport';

// Match the report detail revalidation cadence so both artifacts are rechecked serially at rest.
const refreshMs = 1500;

export interface ContractReviewOpinionScope {
  sessionId: string;
  messageId: string;
  runId: string;
  memberId: string;
  expert: string;
  attempt: number;
  revision: number;
}

type OpinionState =
  | { kind: 'loading' | 'unavailable' }
  | { kind: 'ready'; opinion: NonNullable<ReturnType<typeof readOpinion>> };

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

/**
 * Reads one accepted opinion on explicit open. The reply must prove the whole requested scope; any
 * denial, malformed body, scope change or unmount clears the rendered artifact.
 */
export function ContractReviewOpinion({ id, scope, request }: {
  id?: string;
  scope: ContractReviewOpinionScope;
  request: ExecutionRequest;
}) {
  const { t } = useTranslation();
  const { sessionId, messageId, runId, memberId, expert, attempt, revision } = scope;
  const [state, setState] = useState<OpinionState>({ kind: 'loading' });

  useLayoutEffect(() => {
    let current = true;
    let timer: number | undefined;

    async function refresh() {
      let opinion: ReturnType<typeof readOpinion>;
      let denied = false;
      try {
        const reply = record(await request('contract_review.opinion', {
          session_id: sessionId, messageId, runId, memberId, attempt, revision,
        }));
        if (!current) return;
        const view = record(reply?.view);
        denied = accessDenied(reply) || accessDenied(view) || redacted(reply) || redacted(view);
        if (!denied && reply?.ok !== false && reply?.error == null && reply?.messageId === messageId &&
            reply?.runId === runId && view) {
          const parsed = readOpinion(view);
          // Only this exact artifact may render: member, expected expert, attempt and revision.
          if (parsed && parsed.member === memberId && parsed.expert === expert &&
              parsed.attempt === attempt && parsed.revision === revision) {
            opinion = parsed;
          }
        }
      } catch (error) {
        denied = accessDenied(error);
      }
      if (!current) return;
      setState(opinion ? { kind: 'ready', opinion } : { kind: 'unavailable' });
      // Recheck access serially; a denial requires a new explicit open.
      if (!denied) timer = window.setTimeout(() => void refresh(), refreshMs);
    }

    void refresh();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [attempt, expert, memberId, messageId, request, revision, runId, sessionId]);

  const opinion = state.kind === 'ready' ? state.opinion : undefined;
  return (
    <div id={id} className="space-y-2 border-t border-border pt-2"
      data-testid={opinion ? 'contract-review-opinion-detail' : undefined}>
      {!opinion ? (
        <p role="status" className="text-text-muted" data-testid="contract-review-opinion-notice" data-variant={state.kind}>
          {t(state.kind === 'loading' ? 'contractReview.opinion.loading' : 'contractReview.opinion.unavailable')}
        </p>
      ) : (
        <>
          <p className="font-medium" data-testid="contract-review-opinion-author">
            {opinion.expert} · {opinion.member}
          </p>
          <p className="text-text-muted" data-testid="contract-review-opinion-revision">
            {t('contractReview.revision', { rev: opinion.revision })}
          </p>
          <ReviewFindings findings={opinion.findings} />
        </>
      )}
    </div>
  );
}
