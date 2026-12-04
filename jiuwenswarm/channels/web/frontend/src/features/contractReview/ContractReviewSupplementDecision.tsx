import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { Textarea } from '../../components/ui/Textarea/Textarea';
import type { SupplementCard } from './ContractReviewSupplement';

export interface SupplementDecisionCard extends SupplementCard {
  memberId: string;
  submissionId: string;
  materialId: string;
  version: number;
}

const usages = ['attachment', 'revision'] as const;
type Usage = (typeof usages)[number];

export type SupplementDecisionOutcome =
  | { usage: 'attachment' }
  | { usage: 'revision'; bodyVersion: string; runFrozen: boolean };
export type DecideSupplement = (card: SupplementDecisionCard, usage: Usage, reason: string) => Promise<void>;

export function readSupplementDecisionOutcome(
  value: unknown, card: SupplementDecisionCard, usage: Usage,
): SupplementDecisionOutcome | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const result = value as Record<string, unknown>;
  if (result.messageId !== card.messageId || result.cardId !== card.id || result.submissionId !== card.submissionId ||
      result.usageDecision !== usage || result.ok === false || result.success === false) return null;

  const { bodyVersion, runFrozen } = result;
  const version = typeof bodyVersion === 'string' && /^V[1-9][0-9]*$/.test(bodyVersion)
    ? Number(bodyVersion.slice(1)) : 0;
  const validVersion = Number.isSafeInteger(version) && version > 0 && version <= 0x7fffffff &&
    bodyVersion === `V${version}`;
  if (usage === 'revision') {
    if (typeof bodyVersion !== 'string' || !validVersion) return null;
    return runFrozen === false || (runFrozen === true && version >= 2)
      ? { usage, bodyVersion, runFrozen } : null;
  }
  return (runFrozen === undefined || runFrozen === false) && (bodyVersion == null || validVersion) ? { usage } : null;
}

export function ContractReviewSupplementDecision({ card, outcome, decide }: {
  card: SupplementDecisionCard;
  outcome?: SupplementDecisionOutcome;
  decide: DecideSupplement;
}) {
  const { t } = useTranslation();
  const [usage, setUsage] = useState<Usage | null>(null);
  const [reason, setReason] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [failed, setFailed] = useState(false);
  const busy = useRef(false);

  async function submit() {
    const explanation = reason.trim();
    if (outcome || busy.current || !usage || !explanation) return;
    busy.current = true;
    setSubmitting(true);
    setFailed(false);
    try {
      await decide(card, usage, explanation);
    } catch {
      setFailed(true);
    } finally {
      busy.current = false;
      setSubmitting(false);
    }
  }

  return (
    <article
      className="space-y-2 break-words rounded-lg border border-border bg-card p-3 text-sm text-card-foreground"
      data-testid="contract-review-supplement-decision-card"
      data-variant={card.id}
    >
      <h3 className="font-semibold" data-testid="contract-review-supplement-decision-title">
        {t(outcome ? 'contractReview.supplementDecision.completed' : 'contractReview.supplementDecision.pending')}
      </h3>
      <p data-testid="contract-review-supplement-decision-source">
        {t('contractReview.supplementDecision.source', { memberId: card.memberId, expert: card.expert })}
      </p>
      <p data-testid="contract-review-supplement-decision-material">
        {t('contractReview.supplementDecision.material', { materialId: card.materialId, version: card.version })}
      </p>
      {outcome ? (
        <p role="status" data-testid="contract-review-supplement-decision-outcome" data-variant={outcome.usage}>
          {outcome.usage === 'revision'
            ? t(
                outcome.runFrozen
                  ? 'contractReview.supplementDecision.revisionOutcome'
                  : 'contractReview.supplementDecision.unchangedRevisionOutcome',
                { version: outcome.bodyVersion },
              )
            : t('contractReview.supplementDecision.attachmentOutcome')}
        </p>
      ) : (
        <form
          className="space-y-2"
          data-testid="contract-review-supplement-decision-form"
          onSubmit={(event) => {
            event.preventDefault();
            void submit();
          }}
        >
          <div role="group" aria-label={t('contractReview.supplement.usage')} className="flex flex-wrap gap-2">
            {usages.map((choice) => (
              <Button
                key={choice}
                size="sm"
                variant={usage === choice ? 'primary' : 'secondary'}
                aria-pressed={usage === choice}
                disabled={submitting}
                data-testid={`contract-review-decide-${choice}`}
                onClick={() => { if (!busy.current) setUsage(choice); }}
              >
                {t(`contractReview.supplementDecision.${choice}`)}
              </Button>
            ))}
          </div>
          {usage === 'revision' && (
            <p className="text-warn" data-testid="contract-review-supplement-decision-revision-hint">
              {t('contractReview.supplementDecision.revisionHint')}
            </p>
          )}
          <label className="flex flex-col gap-1">
            {t('contractReview.supplementDecision.reason')}
            <Textarea
              required
              rows={3}
              value={reason}
              disabled={submitting}
              data-testid="contract-review-supplement-decision-reason"
              onChange={setReason}
            />
          </label>
          <Button
            type="submit"
            size="sm"
            variant="primary"
            disabled={!usage || !reason.trim()}
            loading={submitting}
            data-testid="contract-review-confirm-supplement-decision"
          >
            {t('contractReview.supplementDecision.confirm')}
          </Button>
          {failed && (
            <p role="alert" className="text-danger" data-testid="contract-review-supplement-decision-error">
              {t('contractReview.supplementDecision.error')}
            </p>
          )}
        </form>
      )}
    </article>
  );
}
