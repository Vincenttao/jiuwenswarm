import { useId, useLayoutEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';

type ReportRequest = (method: string, params: Record<string, unknown>) => Promise<unknown>;

export interface ReportRef {
  id: string;
  messageId: string;
  planId: string;
  planRev: number;
  runId: string;
  revision: number;
  digest: string;
}

const refreshMs = 1500;
const accessCodes = new Set([
  'NOT_FOUND', 'FORBIDDEN', 'PERMISSION_DENIED', 'ACCESS_DENIED', 'UNAUTHORIZED', 'AUTH_REQUIRED',
  'GONE', 'TOMBSTONED', 'SESSION_TOMBSTONED', 'CONTEXT_CHANGED', 'WS_DISCONNECTED', 'WS_NOT_READY',
]);

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

export function accessDenied(value: unknown): boolean {
  const response = record(value);
  return [response, record(response?.error), record(response?.payload)].some((item) => {
    const { code, status } = item ?? {};
    return (typeof code === 'string' && accessCodes.has(code)) ||
      status === 401 || status === 403 || status === 404 || status === 410 ||
      status === 'permission_denied' || status === 'tombstoned';
  });
}

export function redacted(value: Record<string, unknown> | undefined): boolean {
  return value?.redacted !== undefined && value.redacted !== false;
}

function nonBlank(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

function positiveInt32(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 && value <= 0x7fffffff;
}

export function readFinding(value: unknown) {
  const finding = record(value);
  if (!finding || redacted(finding)) return undefined;
  const { item, result, comment } = finding;
  const basis = record(finding.basis);
  if (!nonBlank(item) || !nonBlank(result) || (comment !== undefined && typeof comment !== 'string') ||
      !basis || redacted(basis)) return undefined;
  const { materialId, version, page, quote } = basis;
  if (!nonBlank(materialId) || !nonBlank(version) || !positiveInt32(page) || !nonBlank(quote)) return undefined;
  return { item, result, comment, basis: { materialId, version, page, quote } };
}

export function readOpinion(value: unknown) {
  const entry = record(value);
  if (!entry || redacted(entry)) return undefined;
  const { member, expert, attempt, revision } = entry;
  const opinion = record(entry.opinion);
  if (!nonBlank(member) || !nonBlank(expert) || !positiveInt32(attempt) || !positiveInt32(revision) ||
      !opinion || redacted(opinion) || !Array.isArray(opinion.findings)) return undefined;
  const findings: NonNullable<ReturnType<typeof readFinding>>[] = [];
  for (const raw of opinion.findings) {
    const finding = readFinding(raw);
    if (!finding) return undefined;
    findings.push(finding);
  }
  return { member, expert, attempt, revision, findings };
}

function readReport(view: Record<string, unknown> | undefined, expected: Pick<ReportRef, 'planId' | 'planRev' | 'revision' | 'digest'>) {
  if (!view || view.planId !== expected.planId || view.rev !== expected.planRev ||
      view.revision !== expected.revision || view.digest !== expected.digest) return undefined;
  const { bodyVersion, instruction, requiresReview } = view;
  if (!nonBlank(bodyVersion) || !nonBlank(instruction) || typeof requiresReview !== 'boolean' ||
      !Array.isArray(view.opinions)) return undefined;
  const opinions = new Map<string, NonNullable<ReturnType<typeof readOpinion>>>();
  for (const raw of view.opinions) {
    const opinion = readOpinion(raw);
    if (!opinion) return undefined;
    const key = JSON.stringify([opinion.member, opinion.attempt, opinion.revision]);
    if (opinions.has(key)) return undefined;
    opinions.set(key, opinion);
  }
  return { bodyVersion, instruction, requiresReview, opinions };
}

type ReportState =
  | { kind: 'loading' | 'unavailable' }
  | { kind: 'ready'; report: NonNullable<ReturnType<typeof readReport>> };

export function ContractReviewReport({ card, coordinator, sessionId, request }: {
  card: ReportRef;
  coordinator: string | null;
  sessionId: string;
  request: ReportRequest;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  return (
    <article
      className="space-y-1 break-words rounded-lg border border-border bg-card px-3 py-2 text-sm text-card-foreground"
      data-testid="contract-review-report-card"
      data-variant={card.id}
    >
      <div className="flex flex-wrap items-baseline gap-x-2">
        <h3 className="font-semibold" data-testid="contract-review-report-status">
          {t('contractReview.reportPublished')}
        </h3>
        <p className="text-text-muted" data-testid="contract-review-report-revision">
          {t('contractReview.revision', { rev: card.revision })}
        </p>
      </div>
      {coordinator && <p className="text-text-muted">{coordinator}</p>}
      <Button size="sm" aria-expanded={open} aria-controls={open ? detailsId : undefined}
        data-testid={`contract-review-open-report-${card.id}`} onClick={() => setOpen(!open)}>
        {t(open ? 'contractReview.report.close' : 'contractReview.report.open')}
      </Button>
      {open && <ReportDetails id={detailsId} card={card} sessionId={sessionId} request={request} />}
    </article>
  );
}

/** Shared finding presentation so published reports and accepted opinions cannot drift apart. */
export function ReviewFindings({ findings }: { findings: NonNullable<ReturnType<typeof readFinding>>[] }) {
  const { t } = useTranslation();
  return (
    <ul className="space-y-2">
      {findings.map(({ item, result, comment, basis }, index) => (
        <li key={index}>
          <p className="whitespace-pre-wrap font-medium">{item}</p>
          <p className="whitespace-pre-wrap">{result}</p>
          {comment && <p className="whitespace-pre-wrap text-text-muted">{comment}</p>}
          <blockquote className="mt-1 border-l-2 border-border pl-2 text-text-muted">
            <p>{basis.materialId} · {basis.version} · {t('contractReview.page', { page: basis.page })}</p>
            <p className="whitespace-pre-wrap">{basis.quote}</p>
          </blockquote>
        </li>
      ))}
    </ul>
  );
}

function ReportDetails({ id, card: { messageId, runId, planId, planRev, revision, digest }, sessionId, request }: {
  id: string;
  card: ReportRef;
  sessionId: string;
  request: ReportRequest;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<ReportState>({ kind: 'loading' });

  useLayoutEffect(() => {
    let current = true;
    let timer: number | undefined;
    const matches = (value: Record<string, unknown>) => (
      (value.messageId === undefined || value.messageId === messageId) &&
      (value.runId === undefined || value.runId === runId) &&
      (value.sessionId === undefined || value.sessionId === sessionId) &&
      (value.session_id === undefined || value.session_id === sessionId)
    );

    async function refresh() {
      let report: ReturnType<typeof readReport>;
      let denied = false;
      try {
        const reply = record(await request('contract_review.report', { session_id: sessionId, messageId, runId, revision }));
        if (!current) return;
        const view = record(reply?.view);
        denied = accessDenied(reply) || accessDenied(view) || redacted(reply) || redacted(view);
        if (!denied && reply?.messageId === messageId && reply.runId === runId && matches(reply) &&
            reply.ok !== false && reply.error == null && view && matches(view)) {
          report = readReport(view, { planId, planRev, revision, digest });
        }
      } catch (error) {
        denied = accessDenied(error);
      }
      if (!current) return;
      setState(report ? { kind: 'ready', report } : { kind: 'unavailable' });
      // Recheck access serially; an authorization failure requires a new explicit open.
      if (!denied) timer = window.setTimeout(() => void refresh(), refreshMs);
    }

    void refresh();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [sessionId, messageId, runId, planId, planRev, revision, digest, request]);

  const report = state.kind === 'ready' ? state.report : undefined;
  return (
    <div id={id} className="space-y-2 border-t border-border pt-2"
      data-testid={report ? 'contract-review-report-detail' : undefined}>
      {!report ? (
        <p role="status" className="text-text-muted" data-testid="contract-review-report-notice" data-variant={state.kind}>
          {t(state.kind === 'loading' ? 'contractReview.report.loading' : 'contractReview.report.unavailable')}
        </p>
      ) : (
        <>
          {report.requiresReview && (
            <p role="status" className="text-warn" data-testid="contract-review-report-review-status">
              {t('contractReview.report.requiresReview')}
            </p>
          )}
          <p className="text-text-muted">{t('contractReview.execution.bodyVersion', { version: report.bodyVersion })}</p>
          <div>
            <h4 className="font-semibold" data-testid="contract-review-report-instruction-label">
              {t('contractReview.instruction')}
            </h4>
            <p className="whitespace-pre-wrap">{report.instruction}</p>
          </div>
          <ul className="space-y-2" aria-label={t('contractReview.roster.opinion')}
            data-testid="contract-review-report-opinions">
            {[...report.opinions].map(([key, { expert, member, findings }]) => (
              <li key={key} className="space-y-1 rounded-md border border-border p-2"
                data-testid="contract-review-report-opinion" data-variant={member}>
                <h4 className="font-medium">{expert} · {member}</h4>
                <ul className="space-y-2">
                  {findings.map(({ item, result, comment, basis }, index) => (
                    <li key={index}>
                      <p className="whitespace-pre-wrap font-medium">{item}</p>
                      <p className="whitespace-pre-wrap">{result}</p>
                      {comment && <p className="whitespace-pre-wrap text-text-muted">{comment}</p>}
                      <blockquote className="mt-1 border-l-2 border-border pl-2 text-text-muted">
                        <p>{basis.materialId} · {basis.version} · {t('contractReview.page', { page: basis.page })}</p>
                        <p className="whitespace-pre-wrap">{basis.quote}</p>
                      </blockquote>
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
