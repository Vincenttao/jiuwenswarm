import { useCallback, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import {
  ExecutionAccessError, parseEvidenceRef, readAttempts, readEvidencePage, readGraph, readStep, readSteps,
  requestExecutionView, type AttemptScope, type EvidenceScope, type ExecutionRequest, type GraphNode,
  type MemberScope, type RunScope, type StepEvent, type StepScope,
} from './contractReviewExecutionModel';

const copy = 'contractReview.execution';
const refreshMs = 1500;

type Loader<T> = () => Promise<T | undefined>;

function useExecutionView<T>(load: Loader<T>, onDenied?: () => void) {
  const [state, setState] = useState<{
    load: Loader<T>;
    view?: T;
    busy: boolean;
    failed: boolean;
    denied?: boolean;
  }>();
  const inFlight = useRef(true);

  useLayoutEffect(() => {
    let current = true;
    let timer: number | undefined;
    async function refresh() {
      inFlight.current = true;
      setState((previous) => previous?.load === load
        ? { ...previous, busy: true }
        : { load, busy: true, failed: false });
      let view: T | undefined;
      try {
        view = await load();
      } catch (error) {
        if (error instanceof ExecutionAccessError) {
          if (!current) return;
          inFlight.current = false;
          setState({ load, busy: false, failed: false, denied: true });
          onDenied?.();
          return;
        }
      }
      if (!current) return;
      inFlight.current = false;
      setState({ load, view, busy: false, failed: view === undefined });
      // Schedule from completion so a slow request cannot overlap the next refresh.
      timer = window.setTimeout(() => void refresh(), refreshMs);
    }
    void refresh();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [load, onDenied]);

  const scopedState = state?.load === load ? state : undefined;
  return {
    view: scopedState?.view,
    busy: scopedState?.busy ?? true,
    failed: scopedState?.failed ?? false,
    denied: scopedState?.denied ?? false,
    inFlight,
  };
}

function ViewNotice({ failed }: { failed: boolean }) {
  const { t } = useTranslation();
  return <p role="status" className="text-text-muted">{t(`${copy}.${failed ? 'retrying' : 'loading'}`)}</p>;
}

type GraphProps = {
  id: string;
  sessionId: string;
  messageId: string;
  runId: string;
  planId: string;
  request: ExecutionRequest;
};

type ExecutionActions = { request: ExecutionRequest; onDenied: () => void };

export function ContractReviewExecution({ id, sessionId, messageId, runId, planId, request }: GraphProps) {
  const { t } = useTranslation();
  const [denied, setDenied] = useState(false);
  const onDenied = useCallback(() => setDenied(true), []);
  const scope = useMemo(() => ({ session_id: sessionId, messageId, runId }), [sessionId, messageId, runId]);
  const titleId = useId();

  return (
    <section id={id} aria-labelledby={titleId} data-testid="contract-review-graph"
      className="space-y-3 rounded-md border border-border p-2">
      <h5 id={titleId} className="font-semibold">{t(`${copy}.title`, { runId })}</h5>
      {denied
        ? <p role="status" className="text-text-muted">{t(`${copy}.denied`)}</p>
        : <ExecutionGraph scope={scope} planId={planId} request={request} onDenied={onDenied} />}
    </section>
  );
}

const memberStates = new Map([
  ['PENDING', 'pendingDispatch'], ['PENDING_DISPATCH', 'pendingDispatch'], ['DISPATCHING', 'dispatching'],
  ['IN_FLIGHT', 'dispatching'], ['PENDING_VERIFICATION', 'pendingVerification'], ['ACCEPTED', 'dispatchAccepted'],
  ['DISPATCH_FAILED', 'dispatchFailed'], ['FAILED', 'failed'], ['DELIVERED', 'delivered'],
  ['DELIVERY_FAILED', 'deliveryFailed'], ['IN_REVIEW', 'inReview'], ['INPUT_REQUIRED', 'inputRequired'],
  ['PENDING_REVIEW', 'pendingReview'], ['OWNER_REVIEW', 'ownerReview'], ['PENDING_RECONCILIATION', 'pendingReconciliation'],
]);

function ExecutionGraph({ scope, planId, request, onDenied }: ExecutionActions & { scope: RunScope; planId: string }) {
  const { t } = useTranslation();
  const [memberId, setMemberId] = useState<string>();
  const load = useCallback(async () => readGraph(await requestExecutionView(request, 'graph', scope), planId),
    [planId, request, scope]);
  const { view, failed } = useExecutionView(load, onDenied);
  const memberScope = useMemo(() => memberId ? { ...scope, memberId } : undefined, [scope, memberId]);

  useLayoutEffect(() => {
    if (memberId && view?.nodes.get(memberId)?.kind !== 'member') setMemberId(undefined);
  }, [view, memberId]);

  if (!view) return <ViewNotice failed={failed} />;
  const nodes = [...view.nodes.values()];
  const edges = [...view.edges.values()];
  const members = nodes.filter((node) => node.kind === 'member');
  const label = (node: GraphNode) => node.label ?? (node.kind === 'member' ? node.id : t(`${copy}.${node.kind}`));
  const fromContract = new Set(edges.filter(({ from }) => from.kind === 'contract').map(({ to }) => to.id));
  const toReport = new Set(edges.filter(({ to }) => to.kind === 'report').map(({ from }) => from.id));

  function documents(kind: 'contract' | 'report') {
    const group = nodes.filter((node) => node.kind === kind);
    if (!group.length) return null;
    return (
      <ul aria-label={t(`${copy}.${kind}`)} className="space-y-1 text-center">
        {group.map((node) => (
          <li key={node.id} className="rounded-md border border-border p-2">
            <div className="font-medium">{label(node)}</div>
            {node.bodyVersion && <div>{t(`${copy}.bodyVersion`, { version: node.bodyVersion })}</div>}
            {node.state && <div>{t(`${copy}.nodeState.${node.state}`, { defaultValue: t('contractReview.roster.unknown') })}</div>}
            {node.outstandingMemberIds && (
              <div className="text-text-muted">
                {node.outstandingMemberIds.length
                  ? t(`${copy}.outstanding`, {
                      members: node.outstandingMemberIds.map((id) => view?.nodes.get(id)?.label ?? id).join(', '),
                    })
                  : t(`${copy}.noOutstanding`)}
              </div>
            )}
          </li>
        ))}
      </ul>
    );
  }

  return (
    <>
      {nodes.length === 0 && <p role="status">{t(`${copy}.emptyGraph`)}</p>}
      {view.rev !== undefined && <p className="text-text-muted">{t('contractReview.revision', { rev: view.rev })}</p>}
      {documents('contract')}
      {members.length > 0 && (
        <div role="group" aria-label={t(`${copy}.members`)} className="space-y-1">
          <p className="text-center text-xs text-text-muted">{t(`${copy}.members`)}</p>
          <ul className="flex flex-wrap items-stretch gap-2">
            {members.map((node) => (
              <li key={node.id} className="flex min-w-0 flex-[1_1_8rem] flex-col text-center">
                {fromContract.has(node.id) && <span aria-hidden="true" className="text-text-muted">↓</span>}
                <div className="grow space-y-1 rounded-md border border-border p-2">
                  <Button size="sm" variant={node.id === memberId ? 'primary' : 'quiet'} className="max-w-full"
                    aria-pressed={node.id === memberId} data-testid={`contract-review-graph-member-${node.id}`}
                    onClick={() => setMemberId(node.id)}>
                    {label(node)}
                  </Button>
                  <p>{t(`contractReview.roster.${memberStates.get(node.state ?? '') ?? 'unknown'}`)}</p>
                  {node.reason && <p className="break-words text-text-muted">{node.reason}</p>}
                  {node.activeAttempt !== undefined && (
                    <p className="text-text-muted">{t(`${copy}.activeAttempt`, { attempt: node.activeAttempt })}</p>
                  )}
                </div>
                {toReport.has(node.id) && <span aria-hidden="true" className="text-text-muted">↓</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {documents('report')}
      {edges.length > 0 && (
        <details>
          <summary className="cursor-pointer text-text-muted">{t(`${copy}.dependencies`)}</summary>
          <ul className="list-disc space-y-1 pl-5">
            {edges.map(({ from, to }) => (
              <li key={JSON.stringify([from.id, to.id])}>{t(`${copy}.dependency`, { from: label(from), to: label(to) })}</li>
            ))}
          </ul>
        </details>
      )}
      {memberScope && view.nodes.get(memberScope.memberId)?.kind === 'member' && (
        <MemberTrace key={memberScope.memberId} scope={memberScope} request={request} onDenied={onDenied} />
      )}
    </>
  );
}

function MemberTrace({ scope, request, onDenied }: ExecutionActions & { scope: MemberScope }) {
  const { t } = useTranslation();
  const titleId = useId();
  const selectId = useId();
  const [chosen, setChosen] = useState<number>();
  const load = useCallback(async () => readAttempts(await requestExecutionView(request, 'attempts', scope)),
    [request, scope]);
  const { view, failed } = useExecutionView(load, onDenied);
  const attempts = view?.attempts;
  const active = view?.activeAttempt;
  const current = attempts?.find(({ attempt }) => attempt === chosen) ?? attempts?.find(({ attempt }) => attempt === active);
  const attemptScope = useMemo(() => current ? { ...scope, attempt: current.attempt } : undefined, [scope, current?.attempt]);

  useLayoutEffect(() => {
    if (chosen !== undefined && !attempts?.some(({ attempt }) => attempt === chosen)) setChosen(undefined);
  }, [chosen, attempts]);

  return (
    <section aria-labelledby={titleId} className="space-y-2 border-t border-border pt-2">
      <h6 id={titleId} className="font-semibold">{t(`${copy}.trace`, { memberId: scope.memberId })}</h6>
      {!attempts ? <ViewNotice failed={failed} /> : attempts.length === 0 ? (
        <p role="status" className="text-text-muted">{t(`${copy}.noAttempts`)}</p>
      ) : (
        <>
          <label htmlFor={selectId} className="block">{t(`${copy}.selectAttempt`)}</label>
          <select id={selectId} className="w-full rounded-md border border-border bg-transparent p-1"
            data-testid="contract-review-trace-attempt" value={current?.attempt ?? ''}
            onChange={(event) => setChosen(Number(event.currentTarget.value))}>
            {!current && <option value="" disabled>{t(`${copy}.chooseAttempt`)}</option>}
            {attempts.map(({ attempt, syncState }) => (
              <option key={attempt} value={attempt}>
                {t(`${copy}.${attempt === active ? 'activeAttempt' : 'attempt'}`, { attempt })}
                {' — '}{t(`${copy}.sync.${syncState}`, { defaultValue: t(`${copy}.sync.unknown`) })}
              </option>
            ))}
          </select>
          {current?.startedAt && (
            <p className="text-text-muted"><time dateTime={current.startedAt}>{current.startedAt}</time></p>
          )}
          {attemptScope && <StepTrace key={attemptScope.attempt} scope={attemptScope} request={request} onDenied={onDenied} />}
        </>
      )}
    </section>
  );
}

function StepTrace({ scope, request, onDenied }: ExecutionActions & { scope: AttemptScope }) {
  const { t } = useTranslation();
  const [cursors, setCursors] = useState([0]);
  const [selected, setSelected] = useState<{ seq: number; revision: number }>();
  const [masked, setMasked] = useState<ReadonlySet<number>>(() => new Set());
  const after = cursors[cursors.length - 1];
  const load = useCallback(async () => readSteps(await requestExecutionView(request, 'steps', { ...scope, after }), after),
    [after, request, scope]);
  const { view, failed, busy, inFlight } = useExecutionView(load, onDenied);
  const selectedEvent = view?.events.find(({ seq }) => seq === selected?.seq);
  const nextCursor = view?.nextCursor;

  function changePage(next: number[]) {
    if (inFlight.current) return;
    inFlight.current = true;
    setSelected(undefined);
    setCursors(next);
  }

  function selectStep(seq: number) {
    // Once inspected, use only the exact-step endpoint for this row's tool label and evidence.
    setMasked((previous) => previous.has(seq) ? previous : new Set(previous).add(seq));
    setSelected((previous) => ({ seq, revision: (previous?.revision ?? 0) + 1 }));
  }

  return (
    <div className="space-y-2">
      {view ? (
        <>
          <TraceProgress view={view} />
          {view.events.length === 0 ? <p className="text-text-muted">{t(`${copy}.noSteps`)}</p> : (
            <ol aria-label={t(`${copy}.steps`)} className="space-y-1">
              {view.events.map((step) => (
                <li key={step.seq}>
                  <Button size="sm" variant="quiet" aria-pressed={selected?.seq === step.seq}
                    data-testid={`contract-review-trace-step-${step.seq}`} onClick={() => selectStep(step.seq)}>
                    {t(`${copy}.sequence`, { seq: step.seq })}
                    {step.redacted ? ` · ${t(`${copy}.hidden`)}` : !masked.has(step.seq) && <StepLabel step={step} />}
                  </Button>
                </li>
              ))}
            </ol>
          )}
        </>
      ) : <ViewNotice failed={failed} />}
      {(cursors.length > 1 || nextCursor !== undefined) && (
        <div role="group" aria-label={t(`${copy}.pagination`)} className="flex flex-wrap items-center gap-2">
          <Button size="sm" disabled={busy || cursors.length === 1} onClick={() => changePage(cursors.slice(0, -1))}>
            {t(`${copy}.previous`)}
          </Button>
          <span role="status" className="text-text-muted">{t('contractReview.page', { page: cursors.length })}</span>
          <Button size="sm" disabled={busy || nextCursor === undefined}
            onClick={() => { if (nextCursor !== undefined) changePage([...cursors, nextCursor]); }}>
            {t(`${copy}.more`)}
          </Button>
        </div>
      )}
      {selected && selectedEvent && (
        <StepDetail
          key={JSON.stringify([
            scope.session_id, scope.messageId, scope.runId, scope.memberId, scope.attempt,
            selected.seq, selected.revision, selectedEvent.redacted,
          ])}
          scope={scope} seq={selected.seq} listRedacted={selectedEvent.redacted} request={request} onDenied={onDenied}
        />
      )}
    </div>
  );
}

function TraceProgress({ view }: { view: NonNullable<ReturnType<typeof readSteps>> }) {
  const { t } = useTranslation();
  const { syncState, contiguousSeq, sourceHighSeq, finalSeq } = view;
  const knownHigh = Math.max(sourceHighSeq ?? 0, finalSeq ?? 0);
  return (
    <div role="status" className="text-xs text-text-muted">
      <p>{t(`${copy}.syncStatus`, { state: t(`${copy}.sync.${syncState}`, { defaultValue: t(`${copy}.sync.unknown`) }) })}</p>
      {sourceHighSeq !== undefined && <p>{t(`${copy}.sourceHigh`, { seq: sourceHighSeq })}</p>}
      {contiguousSeq !== undefined && <p>{t(`${copy}.contiguous`, { seq: contiguousSeq })}</p>}
      <p>{finalSeq === undefined ? t(`${copy}.unknownEnd`) : t(`${copy}.finalSeq`, { seq: finalSeq })}</p>
      {contiguousSeq !== undefined && knownHigh > contiguousSeq && <p>{t(`${copy}.gap`)}</p>}
    </div>
  );
}

function StepLabel({ step }: { step: StepEvent }) {
  const { t } = useTranslation();
  if (step.redacted) return null;
  const kind = step.kind && t(`${copy}.kind.${step.kind}`, { defaultValue: '' });
  const phase = step.phase && t(`${copy}.phase.${step.phase}`, { defaultValue: '' });
  return <>{[kind, step.toolName, phase].filter(Boolean).map((label, index) => <span key={index}> · {label}</span>)}</>;
}

function StepDetail({ scope, seq, listRedacted, request, onDenied }: ExecutionActions & {
  scope: AttemptScope; seq: number; listRedacted: boolean;
}) {
  const { t } = useTranslation();
  const stepScope = useMemo(() => ({ ...scope, seq }), [scope, seq]);
  const load = useCallback(async () => readStep(await requestExecutionView(request, 'step', stepScope), stepScope.seq),
    [request, stepScope]);
  const { view, failed } = useExecutionView(load, onDenied);
  const titleId = useId();
  return (
    <section aria-labelledby={titleId} className="space-y-1 rounded-md border border-border p-2"
      data-testid="contract-review-trace-detail">
      <p id={titleId} className="font-medium">{t(`${copy}.stepDetail`, { seq })}</p>
      {listRedacted || view?.redacted ? <p role="status">{t(`${copy}.hidden`)}</p> : !view ? (
        <ViewNotice failed={failed} />
      ) : (
        <>
          {(view.kind || view.toolName || view.phase) && (
            <p>{t(`${copy}.sequence`, { seq })}<StepLabel step={view} /></p>
          )}
          {view.occurredAt && (
            <p className="text-text-muted"><time dateTime={view.occurredAt}>{view.occurredAt}</time></p>
          )}
          {view.safeError && <p className="break-words">{view.safeError}</p>}
          <StepEvidence scope={stepScope} request={request} refs={view} />
        </>
      )}
    </section>
  );
}

type EvidenceSelection = { ref: string; target: NonNullable<ReturnType<typeof parseEvidenceRef>> };

function StepEvidence({ scope, request, refs }: {
  scope: StepScope;
  request: ExecutionRequest;
  refs: { inputRefs: string[]; outputRefs: string[] };
}) {
  const { t } = useTranslation();
  const previewId = useId();
  const [selected, setSelected] = useState<EvidenceSelection>();
  const active = selected && (refs.inputRefs.includes(selected.ref) || refs.outputRefs.includes(selected.ref))
    ? selected
    : undefined;
  const close = useCallback(() => {
    setSelected((current) => current === selected ? undefined : current);
  }, [selected]);

  useLayoutEffect(() => {
    if (selected && !active) close();
  }, [selected, active, close]);

  return (
    <>
      {(['inputRefs', 'outputRefs'] as const).map((field) => refs[field].length > 0 && (
        <div key={field}>
          <p className="text-text-muted">{t(`${copy}.${field}`)}</p>
          <ul aria-label={t(`${copy}.${field}`)} className="list-disc space-y-1 break-all pl-5">
            {refs[field].map((ref) => {
              const target = parseEvidenceRef(ref);
              const expanded = active?.ref === ref;
              return (
                <li key={ref}>
                  {target ? (
                    <Button size="sm" variant="quiet" className="max-w-full underline"
                      aria-label={t(`${copy}.openEvidence`, { ref })} aria-expanded={expanded}
                      aria-controls={expanded ? previewId : undefined}
                      data-testid={`contract-review-open-evidence-${ref}`}
                      onClick={() => expanded ? close() : setSelected({ ref, target })}>
                      {ref}
                    </Button>
                  ) : ref}
                </li>
              );
            })}
          </ul>
        </div>
      ))}
      {!refs.inputRefs.length && !refs.outputRefs.length && (
        <p className="text-text-muted">{t(`${copy}.noRefs`)}</p>
      )}
      {active && (
        <EvidencePreview
          key={active.ref} id={previewId} scope={scope} selection={active} request={request} onClose={close}
        />
      )}
    </>
  );
}

function EvidencePreview({ id, scope, selection: { ref, target }, request, onClose }: {
  id: string;
  scope: StepScope;
  selection: EvidenceSelection;
  request: ExecutionRequest;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const titleId = useId();
  const evidenceScope = useMemo<EvidenceScope>(() => ({ ...scope, ref }), [scope, ref]);
  const load = useCallback(async () => {
    const view = await requestExecutionView(request, 'evidence', evidenceScope);
    return readEvidencePage(view, target);
  }, [request, evidenceScope, target]);
  const { view, failed, denied } = useExecutionView(load);

  return (
    <section id={id} aria-labelledby={titleId} className="space-y-2 rounded-md border border-border p-2"
      data-testid={view ? 'contract-review-evidence-page' : undefined}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p id={titleId} className="font-medium">{t(`${copy}.evidenceTitle`)}</p>
        <Button size="sm" variant="quiet" onClick={onClose}>{t(`${copy}.closeEvidence`)}</Button>
      </div>
      {view ? (
        <>
          <div className="flex flex-wrap gap-2 text-text-muted">
            <span>{t(`${copy}.evidenceMaterialId`, { materialId: view.materialId })}</span>
            <span>{t(`${copy}.evidenceVersion`, { version: view.version })}</span>
            <span>{t('contractReview.page', { page: view.page })}</span>
          </div>
          <p className="whitespace-pre-wrap break-words">{view.text}</p>
        </>
      ) : denied ? (
        <p role="status" className="text-text-muted">{t(`${copy}.evidenceUnavailable`)}</p>
      ) : <ViewNotice failed={failed} />}
    </section>
  );
}
