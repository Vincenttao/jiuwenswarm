import { useLayoutEffect, useRef, useState, type ChangeEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import {
  ReviewPdfError,
  reviewPdfFingerprint,
  reviewPdfRef,
  submitReviewPdfs,
  validReviewPdfSelection,
  type ReviewMaterialRole,
  type ReviewPdfErrorCode,
} from './contractReviewPdf';

export interface SupplementCard {
  id: string;
  key: string;
  messageId: string;
  planId: string;
  planRev: number;
  runId: string;
  requestId: string;
  attempt: number;
  role: ReviewMaterialRole;
  specialty: string;
  expert: string;
}

export type SupplementRequest = (
  card: SupplementCard,
  method: string,
  params: Record<string, unknown>,
) => Promise<unknown>;

const supplementUsages = ['attachment', 'pending'] as const;
type SupplementUsage = (typeof supplementUsages)[number];

export function NativeReviewSupplement({ cards, sessionId, request, canReply, canShowReceipt }: {
  cards: SupplementCard[];
  sessionId: string;
  request: SupplementRequest;
  canReply: (card: SupplementCard) => boolean;
  canShowReceipt: (card: SupplementCard) => boolean;
}) {
  const { t } = useTranslation();
  const [selected, setSelected] = useState<string | null>(null);
  const [usage, setUsage] = useState<SupplementUsage>('attachment');
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<ReviewPdfErrorCode | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [submitted, setSubmitted] = useState<ReadonlyMap<string, SupplementCard>>(() => new Map());
  const fileInput = useRef<HTMLInputElement>(null);
  const busy = useRef(false);
  const mounted = useRef(false);
  const activeTarget = useRef<string | null>(null);
  const targetKey = cards.some((card) => card.key === selected) ? selected : null;

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useLayoutEffect(() => {
    activeTarget.current = targetKey;
    if (selected && !targetKey) {
      setSelected(null);
      setFile(null);
      setError(null);
    }
  }, [selected, targetKey]);

  function choose(card: SupplementCard | null) {
    if (busy.current || (card && (!canReply(card) || submitted.has(card.key)))) return;
    setSelected(card?.key ?? null);
    setUsage('attachment');
    setFile(null);
    setError(null);
  }

  function chooseFile(event: ChangeEvent<HTMLInputElement>) {
    if (busy.current) return;
    const files = Array.from(event.currentTarget.files ?? []);
    event.currentTarget.value = '';
    const valid = validReviewPdfSelection(files, 1);
    setFile(valid ? files[0] : null);
    setError(valid ? null : 'invalidFiles');
  }

  async function submit(card: SupplementCard) {
    const isCurrent = () => mounted.current && activeTarget.current === card.key && canReply(card);
    if (busy.current || submitted.has(card.key) || !isCurrent()) return;
    if (!file || !validReviewPdfSelection([file], 1)) return setError('invalidFiles');

    const usageDecision = usage;
    busy.current = true;
    setSubmitting(true);
    setError(null);
    try {
      const refs = [await reviewPdfRef(file, card.role)];
      const fingerprint = await reviewPdfFingerprint(['supplement', card.id, usageDecision], refs);
      const receipt = await submitReviewPdfs({
        sessionId,
        fingerprint,
        files: [file],
        refs,
        isCurrent,
        request: (method, params) => request(card, method, params),
        send: (submissionKey, files) => request(card, 'chat.send', {
          session_id: sessionId,
          content: '',
          contract_review: { replyTo: card.id, submissionKey, files, usageDecision },
        }),
      });
      if (receipt && mounted.current && canShowReceipt(card)) {
        // Supplement receipts are not intake receipts and do not restore a plan.
        setSubmitted((previous) => new Map(previous).set(card.key, card));
        setSelected(null);
        setFile(null);
      }
    } catch (error) {
      if (isCurrent()) setError(error instanceof ReviewPdfError ? error.code : 'error');
    } finally {
      busy.current = false;
      if (mounted.current) setSubmitting(false);
    }
  }

  function renderReceipt(card: SupplementCard) {
    return (
      <p key={card.key} role="status" data-testid="contract-review-supplement-receipt" data-variant={card.id}>
        {t('contractReview.supplement.submitted')}
      </p>
    );
  }

  const requestCards = cards.map((card) => {
    const active = card.key === targetKey;
    const accepted = submitted.has(card.key);
    return (
      <article
        key={card.key}
        className="space-y-2 break-words rounded-lg border border-border bg-card p-3 text-sm text-card-foreground"
        data-testid="contract-review-supplement-card"
        data-variant={card.id}
      >
        <h3 className="font-semibold" data-testid="contract-review-supplement-title">
          {t('contractReview.supplement.title')}
        </h3>
        <p data-testid="contract-review-supplement-expert">
          {t('contractReview.supplement.expert', {
            specialty: t(`contractReview.specialty.${card.specialty}`, { defaultValue: card.specialty }),
            expert: card.expert,
          })}
        </p>
        <p data-testid="contract-review-supplement-role">
          {t('contractReview.supplement.role', { role: t(`contractReview.submission.roles.${card.role}`) })}
        </p>
        <p className="text-xs text-text-muted" data-testid="contract-review-supplement-scope">
          {t('contractReview.supplement.scope', { runId: card.runId, attempt: card.attempt, requestId: card.requestId })}
        </p>
        {accepted ? renderReceipt(card) : (
          <Button
            size="sm"
            data-testid={`contract-review-reply-${card.id}`}
            aria-expanded={active}
            disabled={submitting || active}
            onClick={() => choose(card)}
          >
            {t('contractReview.supplement.reply')}
          </Button>
        )}
        {active && (
          <form
            className="space-y-2 rounded-lg border border-border p-3"
            data-testid="contract-review-supplement-form"
            onSubmit={(event) => {
              event.preventDefault();
              void submit(card);
            }}
          >
            <div role="group" aria-label={t('contractReview.supplement.usage')} className="flex flex-wrap gap-2">
              {supplementUsages.map((choice) => (
                <Button
                  key={choice}
                  size="sm"
                  variant={usage === choice ? 'primary' : 'secondary'}
                  aria-pressed={usage === choice}
                  disabled={submitting}
                  data-testid={`contract-review-supplement-usage-${choice}`}
                  onClick={() => { if (!busy.current) setUsage(choice); }}
                >
                  {t(choice === 'attachment' ? 'contractReview.supplement.asAttachment' : 'contractReview.supplement.deferUsage')}
                </Button>
              ))}
            </div>
            <p className="text-xs text-text-muted" data-testid="contract-review-supplement-usage">
              {t(`contractReview.supplement.${usage}`)}
            </p>
            <input
              ref={fileInput}
              type="file"
              accept=".pdf,application/pdf"
              hidden
              aria-label={t('contractReview.supplement.chooseFile')}
              data-testid="contract-review-supplement-file"
              disabled={submitting}
              onChange={chooseFile}
            />
            <Button
              size="sm"
              data-testid="contract-review-supplement-pick-file"
              disabled={submitting}
              onClick={() => fileInput.current?.click()}
            >
              {t('contractReview.supplement.chooseFile')}
            </Button>
            {file && <p data-testid="contract-review-supplement-filename">{file.name}</p>}
            {error && (
              <p role="alert" className="text-danger" data-testid="contract-review-supplement-alert">
                {t(error === 'error' ? 'contractReview.error'
                  : error === 'invalidFiles' || error === 'receiptUnknown' ? `contractReview.supplement.${error}`
                    : `contractReview.submission.${error}`)}
              </p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button
                type="submit"
                size="sm"
                variant="primary"
                data-testid="contract-review-send-supplement"
                disabled={!file}
                loading={submitting}
              >
                {t(submitting ? 'contractReview.supplement.sending' : 'contractReview.supplement.send')}
              </Button>
              <Button
                size="sm"
                variant="quiet"
                data-testid="contract-review-supplement-cancel"
                disabled={submitting}
                onClick={() => choose(null)}
              >
                {t('contractReview.edit.cancel')}
              </Button>
            </div>
          </form>
        )}
      </article>
    );
  });
  return (
    <>
      {requestCards}
      {[...submitted.values()].filter((card) => (
        canShowReceipt(card) && !cards.some(({ key }) => key === card.key)
      )).map(renderReceipt)}
    </>
  );
}
