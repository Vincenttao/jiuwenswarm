import { useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { Textarea } from '../../components/ui/Textarea/Textarea';
import { ContractReviewReport, type ReportRef } from './ContractReviewReport';
import { NativeReviewSupplement, type SupplementCard, type SupplementRequest } from './ContractReviewSupplement';
import {
  ContractReviewSupplementDecision,
  readSupplementDecisionOutcome,
  type DecideSupplement,
  type SupplementDecisionCard,
  type SupplementDecisionOutcome,
} from './ContractReviewSupplementDecision';
import {
  readFeedSnapshot,
  startContractReviewFeed,
  type ContractReviewFeed,
  type FeedSnapshot,
} from './contractReviewEventFeed';
import { isReviewMaterialRole, type ReviewRequest } from './contractReviewPdf';
import {
  publishContractReviewRoster,
  reviewCoordinatorId,
  type ContractReviewActivity,
  type ContractReviewRosterExpert,
  type ContractReviewRosterMember,
  type ReviewDispatchState,
  type ReviewMemberState,
} from './contractReviewRoster';

export { ContractReviewMembers } from './ContractReviewMembers';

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

interface SpecialtyCandidates {
  specialty: string;
  candidates: string[];
}

type ClauseEvidence = { page: number | null; quote: string };

interface ReviewMember extends SpecialtyCandidates {
  selectedExpert: string | null;
  requiredByPolicy: boolean;
  reason: string | null;
  evidence: ClauseEvidence[];
}

interface ReviewPlan {
  rev: number;
  digest: string | null;
  catalogVersion: string | null;
  policyVersion: string | null;
  instruction: string;
  members: ReviewMember[];
  additions: SpecialtyCandidates[];
  pendingDecisions: Map<string, ClauseEvidence[]>;
}

interface SpecialtyExpertChange {
  specialty: string;
  beforeExpert: string | null;
  afterExpert: string | null;
  addedCandidates: string[];
  removedCandidates: string[];
}

interface SelectionChanges {
  catalogBefore: string | null;
  catalogAfter: string | null;
  policyBefore: string | null;
  policyAfter: string | null;
  experts: SpecialtyExpertChange[];
  addedSpecialties: string[];
  removedSpecialties: string[];
}

type SelectionBlock = 'stale' | 'revoked';

type CardState =
  | { kind: 'closed' | 'loading' | 'conflict' | 'error' }
  | {
    kind: 'open';
    plan: ReviewPlan;
    confirmable: boolean;
    pending?: 'confirm' | 'revise';
    failed?: 'confirm' | 'revise';
    changes?: SelectionChanges;
  }
  | { kind: 'blocked'; plan: ReviewPlan; reason: SelectionBlock; refresh: 'idle' | 'pending' | 'failed' }
  | { kind: 'accepted'; plan: ReviewPlan; runId: string };

type EditAction = 'choose' | 'remove' | 'add';
type PlanEdit = { action: EditAction; specialty: string; expert: string; reason: string };

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' ? (value as Record<string, unknown>) : undefined;
}

function nonBlank(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

const dispatchStates = new Map<unknown, ReviewDispatchState>([
  ['PENDING', 'pendingDispatch'],
  ['PENDING_DISPATCH', 'pendingDispatch'],
  ['DISPATCHING', 'dispatching'],
  ['IN_FLIGHT', 'dispatching'],
  ['PENDING_VERIFICATION', 'pendingVerification'],
  ['ACCEPTED', 'dispatchAccepted'],
  ['FAILED', 'dispatchFailed'],
  ['DISPATCH_FAILED', 'dispatchFailed'],
]);

const memberStates = new Map<unknown, ReviewMemberState>([
  ['DELIVERED', 'delivered'],
  ['FAILED', 'failed'],
  ['DELIVERY_FAILED', 'deliveryFailed'],
  ['IN_REVIEW', 'inReview'],
  ['INPUT_REQUIRED', 'inputRequired'],
  ['PENDING_REVIEW', 'pendingReview'],
  ['OWNER_REVIEW', 'ownerReview'],
  ['PENDING_RECONCILIATION', 'pendingReconciliation'],
]);

function readMemberState(value: unknown): ReviewMemberState | undefined {
  const dispatchState = dispatchStates.get(value);
  return memberStates.get(value) ?? (dispatchState === 'dispatchAccepted' ? undefined : dispatchState);
}

function positiveInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
}

function readOpinion(value: unknown): ContractReviewActivity['opinion'] {
  const opinion = record(value);
  if (!opinion || !positiveInteger(opinion.revision)) return undefined;
  const { state, revision, reasonCode } = opinion;
  if (state === 'ACCEPTED' || state === 'PENDING_REVIEW') return { state, revision };
  if (state === 'REJECTED') {
    return typeof reasonCode === 'string' && /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(reasonCode)
      ? { state, revision, reasonCode }
      : { state, revision };
  }
  return undefined;
}

function readActivity(value: unknown): ContractReviewActivity | undefined {
  const activity = record(value);
  if (!activity || !positiveInteger(activity.attempt)) return undefined;
  const { attempt } = activity;
  const operations: ContractReviewActivity['operations'] = [];
  const seen = new Set<string>();
  if (Array.isArray(activity.operations)) {
    for (const value of activity.operations) {
      const operation = record(value);
      if (!operation || operation.attempt !== attempt) continue;
      const { operationKey, action, taskId } = operation;
      const state = dispatchStates.get(operation.state);
      if (!nonBlank(operationKey) || seen.has(operationKey) || (action !== 'admit' && action !== 'resume') || !state) {
        continue;
      }
      if (state === 'dispatchAccepted') {
        if (!nonBlank(taskId)) continue;
        operations.push({ operationKey, action, state, taskId });
      } else {
        operations.push({ operationKey, action, state });
      }
      seen.add(operationKey);
    }
  }
  return {
    attempt,
    memberState: readMemberState(activity.memberState),
    operations,
    opinion: readOpinion(activity.opinion),
    // Only an explicit authorized flag makes this attempt retryable; nothing is inferred.
    ...(activity.retryable === true ? { retryable: true as const } : {}),
  };
}

type SnapshotExpert = Omit<ContractReviewRosterExpert, 'activity' | 'taskState'>;

function readExpert(entity: Record<string, unknown> | undefined): SnapshotExpert | null {
  const payload = record(entity?.payload);
  if (!nonBlank(entity?.entity_id) || !payload) return null;
  const { messageId, planId, runId, memberId, specialty, expert } = payload;
  if (!nonBlank(messageId) || !nonBlank(planId) || !nonBlank(runId) || !nonBlank(memberId) ||
      !nonBlank(specialty) || !nonBlank(expert)) return null;
  const key = JSON.stringify([runId, memberId, messageId, planId, specialty, expert]);
  return { kind: 'expert', key, messageId, planId, runId, memberId, specialty, expert };
}

function positiveInt32(value: unknown): value is number {
  return positiveInteger(value) && value <= 0x7fffffff;
}

function readReportRef(entityId: unknown, payload: Record<string, unknown>): ReportRef | null {
  const { messageId, planId, planRev, runId, revision, digest } = payload;
  if (
    !nonBlank(messageId) || !nonBlank(planId) || !nonBlank(runId) ||
    !positiveInt32(planRev) || !positiveInt32(revision) ||
    typeof digest !== 'string' || digest.length !== 64 || !/^[0-9a-f]{64}$/.test(digest)
  ) return null;
  const id = `${runId}:report:${revision}`;
  return entityId === id ? { id, messageId, planId, planRev, runId, revision, digest } : null;
}

function readSupplementScope(payload: Record<string, unknown>) {
  const { messageId, planId, planRev, runId, memberId, attempt, requestId, role } = payload;
  if (
    !nonBlank(messageId) || !nonBlank(planId) || !positiveInt32(planRev) ||
    !nonBlank(runId) || !nonBlank(memberId) || !positiveInt32(attempt) || !nonBlank(requestId) ||
    !isReviewMaterialRole(role)
  ) return null;
  return { messageId, planId, planRev, runId, memberId, attempt, requestId, role };
}

function readSupplementRef(id: unknown, payload: Record<string, unknown>) {
  if (typeof id !== 'string' || id.length !== 75 || !/^supplement-[0-9a-f]{64}$/.test(id)) return null;
  const scope = readSupplementScope(payload);
  return scope && { id, ...scope };
}

function readSupplementDecisionRef(payload: Record<string, unknown>) {
  const scope = readSupplementScope(payload);
  const { submissionId, materialId, version } = payload;
  if (!scope || !nonBlank(submissionId) || !nonBlank(materialId) || !positiveInt32(version)) return null;
  return { ...scope, submissionId, materialId, version };
}

function readSnapshot(value: unknown, unavailable: ReadonlySet<string>) {
  const snapshot = record(value);
  const refs = new Map<string, PlanRef>();
  const reportRefs: ReportRef[] = [];
  const supplementRefs: NonNullable<ReturnType<typeof readSupplementRef>>[] = [];
  const decisionRefs: [string, ReturnType<typeof readSupplementDecisionRef>][] = [];
  if (Array.isArray(snapshot?.cards)) {
    for (const value of snapshot.cards) {
      const card = record(value);
      const payload = record(card?.payload);
      if (card?.kind !== 'card' || !payload) continue;
      if (payload.type === 'report') {
        const report = readReportRef(card.entity_id, payload);
        if (report) reportRefs.push(report);
        continue;
      }
      if (payload.type === 'supplement-request') {
        const supplement = readSupplementRef(card.entity_id, payload);
        if (supplement) supplementRefs.push(supplement);
        continue;
      }
      if (payload.type === 'supplement-decision') {
        const id = card.entity_id;
        if (typeof id === 'string' && id.length === 84 && /^supplement-decision-[0-9a-f]{64}$/.test(id)) {
          decisionRefs.push([id, readSupplementDecisionRef(payload)]);
        }
        continue;
      }
      const { messageId, planId, rev } = payload;
      if (!nonBlank(messageId) || unavailable.has(messageId) || !nonBlank(planId) ||
          typeof rev !== 'number' || !Number.isSafeInteger(rev) || rev < 0) continue;
      const previous = refs.get(messageId);
      if (!previous || rev > previous.rev) refs.set(messageId, { messageId, planId, rev });
    }
  }

  // Keep task evidence scoped to the full assignment identity, not just the run or specialty.
  const assignments = new Map<string, Pick<ContractReviewRosterExpert, 'taskState' | 'activity'>>();
  if (Array.isArray(snapshot?.tasks)) {
    for (const value of snapshot.tasks) {
      const task = record(value);
      if (task?.kind !== 'task') continue;
      const payload = record(task.payload);
      const taskState = readMemberState(payload?.state);
      const expert = readExpert(task);
      if (expert && taskState && refs.get(expert.messageId)?.planId === expert.planId) {
        assignments.set(expert.key, { taskState, activity: readActivity(payload?.activity) });
      }
    }
  }
  let coordinator: string | null = null;
  const experts = new Map<string, ContractReviewRosterExpert>();
  if (Array.isArray(snapshot?.members)) {
    for (const value of snapshot.members) {
      const member = record(value);
      if (member?.kind !== 'member') continue;
      if (member.entity_id === reviewCoordinatorId) {
        const displayName = record(member.payload)?.displayName;
        if (nonBlank(displayName)) coordinator = displayName;
        continue;
      }
      const expert = readExpert(member);
      const assignment = expert && assignments.get(expert.key);
      if (expert && assignment) {
        experts.set(JSON.stringify([expert.runId, expert.memberId]), { ...expert, ...assignment });
      }
    }
  }

  const roster = [...experts.values()];
  const runs = new Set(roster.map(({ messageId, planId, runId }) => JSON.stringify([messageId, planId, runId])));
  const reports = new Map<string, ReportRef>();
  for (const report of reportRefs) {
    const { id, messageId, planId, planRev, runId } = report;
    const plan = refs.get(messageId);
    // The plan card records the intake revision, not necessarily the one confirmed for the run.
    if (!plan || plan.planId !== planId || planRev < plan.rev) continue;
    if (runs.has(JSON.stringify([messageId, planId, runId])) && !reports.has(id)) reports.set(id, report);
  }

  function supplementExpert({ messageId, planId, planRev, runId, memberId }: NonNullable<ReturnType<typeof readSupplementScope>>) {
    const plan = refs.get(messageId);
    const expert = experts.get(JSON.stringify([runId, memberId]));
    return plan?.planId === planId && planRev >= plan.rev && expert?.messageId === messageId && expert.planId === planId
      ? expert : null;
  }

  const supplements = new Map<string, SupplementCard | null>();
  for (const ref of supplementRefs) {
    const { id, planRev, attempt, requestId, role } = ref;
    const expert = supplementExpert(ref);
    if (!expert) continue;
    const key = JSON.stringify([id, expert.key, planRev, attempt, requestId, role]);
    const previous = supplements.get(id);
    if (previous === undefined) {
      supplements.set(id, { ...ref, key, specialty: expert.specialty, expert: expert.expert });
    } else if (previous?.key !== key) {
      // One opaque ID must not refer to two different assignments or requests.
      supplements.set(id, null);
    }
  }

  const decisions = new Map<string, SupplementDecisionCard | null>();
  for (const [id, ref] of decisionRefs) {
    const expert = ref && supplementExpert(ref);
    if (!ref || !expert) {
      decisions.set(id, null);
      continue;
    }
    const { planRev, attempt, requestId, role, submissionId, materialId, version } = ref;
    const key = JSON.stringify([id, expert.key, planRev, attempt, requestId, role, submissionId, materialId, version]);
    const previous = decisions.get(id);
    if (previous === undefined) {
      decisions.set(id, { ...ref, id, key, specialty: expert.specialty, expert: expert.expert });
    } else if (previous?.key !== key) {
      decisions.set(id, null);
    }
  }
  return {
    cards: [...refs.values()],
    reports: [...reports.values()],
    supplements: [...supplements.values()].flatMap((card) => card ? [card] : []),
    decisions,
    coordinator,
    experts: roster,
  };
}

function eligibleCandidates(values: unknown): string[] {
  const ids = new Set<string>();
  if (Array.isArray(values)) {
    for (const value of values) {
      const candidate = record(value);
      if (candidate?.eligible === true && nonBlank(candidate.id)) ids.add(candidate.id);
    }
  }
  return [...ids];
}

function readEvidence(value: unknown): ClauseEvidence | null {
  const item = record(value);
  if (!item || !nonBlank(item.quote)) return null;
  return { page: typeof item.page === 'number' ? item.page : null, quote: item.quote };
}

function readPendingDecisions(value: unknown): ReviewPlan['pendingDecisions'] {
  const assessment = record(value);
  const decisions = new Map<string, ClauseEvidence[]>();
  if (Array.isArray(assessment?.needsConfirmation)) {
    for (const specialty of assessment.needsConfirmation) {
      if (nonBlank(specialty)) decisions.set(specialty, []);
    }
  }
  if (Array.isArray(assessment?.evidence)) {
    for (const value of assessment.evidence) {
      const specialty = record(value)?.specialty;
      const evidence = readEvidence(value);
      if (nonBlank(specialty) && evidence) decisions.get(specialty)?.push(evidence);
    }
  }
  return decisions;
}

function readVersionLabel(value: unknown): string | null {
  if (nonBlank(value)) return value;
  const versions = record(value);
  if (!versions) return null;
  const parts: string[] = [];
  for (const [key, version] of Object.entries(versions)) {
    if (nonBlank(version)) parts.push(`${key}=${version}`);
    else if (typeof version === 'number' && Number.isFinite(version)) parts.push(`${key}=${version}`);
  }
  return parts.length ? parts.join(', ') : null;
}

function readPlan(plan: Record<string, unknown>, rev: number): ReviewPlan | null {
  if (!nonBlank(plan.instruction) || !Array.isArray(plan.members)) return null;
  const pendingDecisions = readPendingDecisions(plan.assessment);
  const members: ReviewMember[] = [];
  const specialties = new Set<string>();
  for (const value of plan.members) {
    const member = record(value);
    if (!member || !nonBlank(member.specialty) || specialties.has(member.specialty)) return null;
    specialties.add(member.specialty);
    const evidence: ClauseEvidence[] = [];
    if (Array.isArray(member.evidence)) {
      for (const value of member.evidence) {
        const item = readEvidence(value);
        if (item) evidence.push(item);
      }
    }
    for (const item of pendingDecisions.get(member.specialty) ?? []) {
      if (!evidence.some(({ page, quote }) => page === item.page && quote === item.quote)) evidence.push(item);
    }
    members.push({
      specialty: member.specialty,
      candidates: eligibleCandidates(member.candidates),
      selectedExpert: nonBlank(member.selectedExpert) ? member.selectedExpert : null,
      requiredByPolicy: member.requiredByPolicy !== false,
      reason: nonBlank(member.reason) ? member.reason : null,
      evidence,
    });
  }
  const additions: SpecialtyCandidates[] = [];
  if (Array.isArray(plan.additions)) {
    for (const value of plan.additions) {
      const addition = record(value);
      if (!addition || !nonBlank(addition.specialty) || specialties.has(addition.specialty)) continue;
      const candidates = eligibleCandidates(addition.candidates);
      if (!candidates.length) continue;
      additions.push({ specialty: addition.specialty, candidates });
      specialties.add(addition.specialty);
    }
  }
  return {
    rev,
    instruction: plan.instruction,
    digest: typeof plan.digest === 'string' ? plan.digest : null,
    catalogVersion: readVersionLabel(plan.catalogVersion),
    policyVersion: readVersionLabel(plan.policyVersion) ?? readVersionLabel(plan.policyVersions),
    members,
    additions,
    pendingDecisions,
  };
}

function readReadyPlan(value: unknown, card: PlanRef, minRev: number): CardState {
  const result = record(value);
  if (result?.status !== 'plan_ready') return { kind: 'error' };
  const details = record(result.plan);
  const rev = details?.rev;
  if (result.messageId !== card.messageId || !details || details.planId !== card.planId ||
      typeof rev !== 'number' || !Number.isSafeInteger(rev) || rev < minRev) {
    return { kind: 'conflict' };
  }
  const plan = readPlan(details, rev);
  if (!plan) return { kind: 'error' };
  if (nonBlank(details.runId)) return { kind: 'accepted', plan, runId: details.runId };
  const needsConfirmation = record(details.assessment)?.needsConfirmation;
  return { kind: 'open', plan, confirmable: !Array.isArray(needsConfirmation) || !needsConfirmation.length };
}

const accessCodes = new Set([
  'NOT_FOUND', 'FORBIDDEN', 'PERMISSION_DENIED', 'ACCESS_DENIED', 'UNAUTHORIZED', 'AUTH_REQUIRED',
  'GONE', 'TOMBSTONED', 'SESSION_TOMBSTONED', 'CONTEXT_CHANGED',
]);

function isAccessError(code: unknown): boolean {
  return typeof code === 'string' && accessCodes.has(code);
}

function isUnavailable(value: unknown): boolean {
  const result = record(value);
  const status = result?.status;
  return (
    isAccessError(result?.code) ||
    isAccessError(record(result?.error)?.code) ||
    isAccessError(record(result?.payload)?.code) ||
    status === 401 || status === 403 || status === 404 || status === 410 ||
    status === 'tombstoned' || status === 'permission_denied'
  );
}

function isConflict(code: unknown): boolean {
  return (
    code === 'CONFLICT' ||
    code === 'PLAN_CONFLICT' ||
    code === 'REVISION_CONFLICT' ||
    code === 'SELECTION_STALE' ||
    code === 'EDIT_CONFLICT' ||
    code === 'PLAN_CONFIRMED' ||
    code === 'PLAN_INTAKE_MISMATCH'
  );
}

const selectionBlockCodes = new Map<unknown, SelectionBlock>([
  ['SELECTION_STALE', 'stale'],
  ['EXPERT_GRANT_REVOKED', 'revoked'],
]);

/**
 * A rejected confirm selection is neither an access revocation nor an ordinary revision conflict,
 * so it is read before either of those generic classifications. Direct RPC errors and wrapped
 * error envelopes carry the same code.
 */
function readSelectionBlock(value: unknown): SelectionBlock | null {
  const result = record(value);
  for (const code of [result?.code, record(result?.error)?.code, record(result?.payload)?.code]) {
    const reason = selectionBlockCodes.get(code);
    if (reason) return reason;
  }
  return null;
}

/** Candidate pools span active members and optional additions, so a specialty can change without a roster slot. */
function candidatePools(plan: ReviewPlan): Map<string, string[]> {
  const pools = new Map<string, string[]>();
  for (const { specialty, candidates } of [...plan.members, ...plan.additions]) {
    const known = pools.get(specialty) ?? [];
    pools.set(specialty, [...known, ...candidates.filter((id) => !known.includes(id))]);
  }
  return pools;
}

/** Describes only what the refresh actually changed, so the owner re-confirms the current plan. */
function readSelectionChanges(before: ReviewPlan, after: ReviewPlan): SelectionChanges {
  const previousPools = candidatePools(before);
  const nextPools = candidatePools(after);
  const previousExpert = new Map(before.members.map((member): [string, string | null] =>
    [member.specialty, member.selectedExpert]));
  const currentExpert = new Map(after.members.map((member): [string, string | null] =>
    [member.specialty, member.selectedExpert]));
  const experts: SpecialtyExpertChange[] = [];
  for (const specialty of new Set([...previousPools.keys(), ...nextPools.keys()])) {
    const candidates = previousPools.get(specialty) ?? [];
    const replacement = nextPools.get(specialty) ?? [];
    const addedCandidates = replacement.filter((id) => !candidates.includes(id));
    const removedCandidates = candidates.filter((id) => !replacement.includes(id));
    const beforeExpert = previousExpert.get(specialty) ?? null;
    const afterExpert = currentExpert.get(specialty) ?? null;
    if (beforeExpert !== afterExpert || addedCandidates.length || removedCandidates.length) {
      experts.push({ specialty, beforeExpert, afterExpert, addedCandidates, removedCandidates });
    }
  }
  const previous = new Set(before.members.map(({ specialty }) => specialty));
  const current = new Set(after.members.map(({ specialty }) => specialty));
  return {
    catalogBefore: before.catalogVersion,
    catalogAfter: after.catalogVersion,
    policyBefore: before.policyVersion,
    policyAfter: after.policyVersion,
    experts,
    addedSpecialties: after.members.filter(({ specialty }) => !previous.has(specialty)).map(({ specialty }) => specialty),
    removedSpecialties: before.members.filter(({ specialty }) => !current.has(specialty)).map(({ specialty }) => specialty),
  };
}

const receiptEvent = 'contract-review-submitted';
const receiptLimit = 32;
const pollDelayMs = 750;
const snapshotPollDelayMs = 1800;

type ReceiptProgress = { kind: 'pending' } | { kind: 'failed'; scanned: boolean; page: number | null };
type Receipt = { progress: ReceiptProgress | null; timer?: number };
type DecisionView = { card: SupplementDecisionCard; outcome?: SupplementDecisionOutcome };

interface TimelineView {
  request: ReviewRequest;
  snapshot: ReturnType<typeof readSnapshot>;
  progress: { messageId: string; state: ReceiptProgress }[];
  decisions: DecisionView[];
  decideSupplement: DecideSupplement;
  remove: (messageId: string) => void;
  canReply: (card: SupplementCard) => boolean;
  canShowSupplementReceipt: (card: SupplementCard) => boolean;
  requestSupplement: SupplementRequest;
}

function isReceiptId(value: unknown): value is string {
  return typeof value === 'string' && value.length === 32 && /^[0-9a-f]{32}$/i.test(value);
}

function recentReceiptIds(values: unknown[]): string[] {
  const ids = new Set<string>();
  for (let index = values.length - 1; index >= 0 && ids.size < receiptLimit; index--) {
    const id = values[index];
    if (isReceiptId(id)) ids.add(id);
  }
  return [...ids].reverse();
}

function parseReceiptIds(raw: string | null): string[] {
  try {
    const values: unknown = JSON.parse(raw ?? 'null');
    return Array.isArray(values) ? recentReceiptIds(values) : [];
  } catch {
    return [];
  }
}

export function ContractReviewTimeline({ sessionId, connected, request }: TimelineProps) {
  if (!connected || !sessionId) return null;
  return <SessionReviewTimeline key={sessionId} sessionId={sessionId} request={request} />;
}

function SessionReviewTimeline({ sessionId, request }: { sessionId: string; request: ReviewRequest }) {
  const { t } = useTranslation();
  const [view, setView] = useState<TimelineView | null>(null);

  // Invalidate the roster at commit, before the native panel can paint stale detail.
  useLayoutEffect(() => {
    setView(null);
    const storageKey = `workswarm.contractReview.pending:${sessionId}`;
    const receipts = new Map<string, Receipt>();
    const unavailable = new Set<string>();
    const decisionWrites = new Map<string, { card: SupplementDecisionCard }>();
    const decisionResults = new Map<string, DecisionView>();
    let snapshot: TimelineView['snapshot'] | null = null;
    let current = true;
    let denied = false;
    let snapshotInFlight = false;
    let snapshotQueued = false;
    // A reset authorizes a replacement LOAD; a response from an earlier epoch is not evidence.
    let authorizationEpoch = 0;
    // A reset invalidates the rendered view until an authoritative snapshot replaces the cursor.
    let refetchPending = false;
    let snapshotTimer: number | undefined;
    let rawSnapshot: FeedSnapshot | null = null;
    let feed: ContractReviewFeed | null = null;

    try {
      for (const id of parseReceiptIds(window.localStorage.getItem(storageKey))) {
        receipts.set(id, { progress: { kind: 'pending' } });
      }
    } catch {
      // Live submissions still work when browser storage is blocked.
    }

    function updateStorage(update: (ids: string[]) => string[]) {
      try {
        const storage = window.localStorage;
        const raw = storage.getItem(storageKey);
        const ids = recentReceiptIds(update(parseReceiptIds(raw)));
        const next = ids.length ? JSON.stringify(ids) : null;
        if (next === raw) return;
        if (next === null) storage.removeItem(storageKey);
        else storage.setItem(storageKey, next);
      } catch {
        // Receipt persistence is best effort.
      }
    }

    function publish() {
      if (refetchPending) {
        // Keep the prior timeline, roster and receipts private until an authorized snapshot
        // returns; nothing derived from the invalidated view may stay rendered.
        setView(null);
        publishContractReviewRoster(sessionId, []);
        return;
      }
      const decisions = new Map<string, DecisionView>();
      for (const [id, card] of snapshot?.decisions ?? []) {
        if (card) decisions.set(id, { card });
      }
      for (const [id, { card }] of decisionWrites) {
        if (snapshot?.decisions.get(id)?.key !== card.key) decisionWrites.delete(id);
      }
      for (const [id, completed] of decisionResults) {
        const { card } = completed;
        const sourceVisible = snapshot?.cards.some(({ messageId, planId }) =>
          messageId === card.messageId && planId === card.planId,
        );
        const live = snapshot?.decisions.get(id);
        // Keep a verified outcome after its pending card is consumed, but not after scope changes.
        if (sourceVisible && (live === undefined || live?.key === card.key)) decisions.set(id, completed);
        else decisionResults.delete(id);
      }
      setView(snapshot && {
        request,
        snapshot,
        progress: [...receipts].flatMap(([messageId, { progress }]) =>
          progress ? [{ messageId, state: progress }] : [],
        ),
        decisions: [...decisions.values()],
        decideSupplement,
        remove: removeReceiptAndCard,
        canReply,
        canShowSupplementReceipt,
        requestSupplement,
      });
      const roster: ContractReviewRosterMember[] = [];
      if (snapshot?.cards.length) {
        if (snapshot.coordinator) {
          roster.push({ kind: 'coordinator', key: reviewCoordinatorId, displayName: snapshot.coordinator });
        }
        roster.push(...snapshot.experts);
      }
      publishContractReviewRoster(sessionId, roster);
    }

    function canShowSupplementReceipt(card: SupplementCard): boolean {
      // A successful POST may remove the request card before its receipt arrives.
      return current && !denied && snapshot?.cards.some(({ messageId, planId, rev }) => (
        messageId === card.messageId && planId === card.planId && rev <= card.planRev
      )) === true;
    }

    function canReply(card: SupplementCard): boolean {
      // Async hashing and uploads must consult the latest authorized snapshot, not the rendered one.
      return current && !denied && snapshot?.supplements.some(({ key }) => key === card.key) === true;
    }

    const requestSupplement: SupplementRequest = async (card, method, params) => {
      if (!canReply(card)) return;
      try {
        const result = await request(method, params);
        if (canReply(card) && isUnavailable(result)) removeReceiptAndCard(card.messageId);
        return result;
      } catch (error) {
        if (canReply(card) && isUnavailable(error)) removeReceiptAndCard(card.messageId);
        throw error;
      }
    };

    const decideSupplement: DecideSupplement = async (card, usageDecision, reason) => {
      if (!current || denied || snapshot?.decisions.get(card.id)?.key !== card.key ||
          decisionWrites.has(card.id) || decisionResults.has(card.id) || !reason.trim()) return;
      const write = { card };
      decisionWrites.set(card.id, write);
      const isCurrent = () => current && !denied && decisionWrites.get(card.id) === write;
      try {
        const value = await request('contract_review.supplement_decide', {
          session_id: sessionId, messageId: card.messageId, cardId: card.id, usageDecision, reason,
        });
        if (!isCurrent()) return;
        if (isUnavailable(value)) throw value;
        const outcome = readSupplementDecisionOutcome(value, card, usageDecision);
        if (!outcome) throw new Error('Invalid supplement decision receipt');
        decisionResults.set(card.id, { card, outcome });
        publish();
        void loadSnapshot();
      } catch (error) {
        if (!isCurrent()) return;
        if (isUnavailable(error)) removeReceiptAndCard(card.messageId);
        else throw error;
      } finally {
        if (decisionWrites.get(card.id) === write) decisionWrites.delete(card.id);
      }
    };

    function removeReceiptAndCard(messageId: string) {
      if (!current || denied) return;
      unavailable.add(messageId);
      window.clearTimeout(receipts.get(messageId)?.timer);
      receipts.delete(messageId);
      updateStorage((ids) => ids.filter((id) => id !== messageId));
      if (snapshot) {
        snapshot = {
          ...snapshot,
          cards: snapshot.cards.filter((card) => card.messageId !== messageId),
          reports: snapshot.reports.filter((report) => report.messageId !== messageId),
          supplements: snapshot.supplements.filter((card) => card.messageId !== messageId),
          decisions: new Map([...snapshot.decisions].filter(([, card]) => card?.messageId !== messageId)),
          experts: snapshot.experts.filter((member) => member.messageId !== messageId),
        };
      }
      publish();
    }

    function clearTimers() {
      window.clearTimeout(snapshotTimer);
      for (const receipt of receipts.values()) window.clearTimeout(receipt.timer);
    }

    function denySession() {
      denied = true;
      stopFeed();
      clearTimers();
      receipts.clear();
      snapshot = null;
      updateStorage(() => []);
      publish();
    }

    function stopFeed() {
      feed?.stop();
      feed = null;
    }

    function startFeed() {
      stopFeed();
      if (!current || denied || !rawSnapshot) return;
      feed = startContractReviewFeed({
        request,
        sessionId,
        unavailable: isUnavailable,
        live: () => current && !denied && rawSnapshot !== null,
        snapshot: () => rawSnapshot,
        applied(next) {
          if (!current || denied) return;
          rawSnapshot = next;
          snapshot = readSnapshot(next, unavailable);
          publish();
        },
        reset() {
          if (!current || denied) return;
          // Any LOAD started before this point belongs to an earlier authorization.
          authorizationEpoch += 1;
          // The view tag moved: drop the cursor, clear and stop the feed, and refetch until an
          // authorized snapshot arrives. Verified receipts stay in memory meanwhile.
          refetchPending = true;
          stopFeed();
          rawSnapshot = null;
          publish();
          void loadSnapshot();
        },
        denied() {
          denySession();
        },
      });
    }

    async function loadSnapshot() {
      if (!current || denied) return;
      if (snapshotInFlight) {
        snapshotQueued = true;
        return;
      }
      window.clearTimeout(snapshotTimer);
      snapshotTimer = undefined;
      snapshotInFlight = true;
      const epoch = authorizationEpoch;
      try {
        const value = await request('contract_review.snapshot', { session_id: sessionId });
        if (!current || denied || epoch !== authorizationEpoch) return;
        if (isUnavailable(value)) {
          denySession();
          return;
        }
        const incoming = readFeedSnapshot(value);
        // The applied cursor already covers this response; keep the prior UI and the live feed.
        if (incoming && rawSnapshot && incoming.viewTag === rawSnapshot.viewTag &&
            rawSnapshot.highSequence > incoming.highSequence) return;

        refetchPending = false;
        const firstSnapshot = snapshot === null;
        // A tagged snapshot seeds the ordered feed; an untagged one keeps the legacy poll.
        rawSnapshot = incoming ?? null;
        snapshot = readSnapshot(incoming ?? value, unavailable);
        if (firstSnapshot) {
          updateStorage((ids) => [...ids, ...receipts.keys()]);
          for (const [id, receipt] of receipts) void poll(id, receipt);
        } else {
          const completed = new Set(snapshot.cards.filter(({ messageId }) => receipts.get(messageId)?.progress === null)
            .map(({ messageId }) => messageId));
          if (completed.size) updateStorage((ids) => ids.filter((id) => !completed.has(id)));
        }
        publish();
        startFeed();
      } catch (error) {
        if (current && !denied && epoch === authorizationEpoch && isUnavailable(error)) denySession();
      } finally {
        snapshotInFlight = false;
        if (current && !denied) {
          if (snapshotQueued) {
            snapshotQueued = false;
            void loadSnapshot();
          } else if (feed === null && (refetchPending || snapshot?.cards.length || (!snapshot && receipts.size))) {
            const delay = snapshot ? snapshotPollDelayMs : pollDelayMs;
            snapshotTimer = window.setTimeout(() => void loadSnapshot(), delay);
          }
        }
      }
    }

    async function poll(messageId: string, receipt: Receipt) {
      const isCurrent = () => current && !denied && receipts.get(messageId) === receipt;
      if (!isCurrent() || !snapshot || receipt.progress?.kind !== 'pending') return;
      try {
        const result = record(await request('contract_review.status', { session_id: sessionId, messageId }));
        if (!isCurrent()) return;
        if ((result?.messageId === undefined || result.messageId === messageId) && isUnavailable(result)) {
          removeReceiptAndCard(messageId);
          return;
        }
        if (result?.messageId === messageId) {
          if (result.status === 'plan_ready') {
            // Status is not a timeline card. Only the native snapshot can supply one.
            receipt.progress = null;
            publish();
            void loadSnapshot();
            return;
          }
          if (result.status === 'failed') {
            const error = record(result.error);
            const scanned = error?.code === 'PDF_PAGE_NO_TEXT';
            const page = error?.page;
            receipt.progress = {
              kind: 'failed',
              scanned,
              page: scanned && typeof page === 'number' && Number.isSafeInteger(page) && page > 0 ? page : null,
            };
            // Retain only the ID so a later visit can recheck and display the failure safely.
            publish();
            return;
          }
        }
      } catch (error) {
        if (!isCurrent()) return;
        if (isUnavailable(error)) {
          removeReceiptAndCard(messageId);
          return;
        }
      }
      receipt.timer = window.setTimeout(() => void poll(messageId, receipt), pollDelayMs);
    }

    function onSubmitted(event: Event) {
      const detail = record((event as CustomEvent<unknown>).detail);
      if (!current || detail?.sessionId !== sessionId || !isReceiptId(detail.messageId)) return;
      const { messageId } = detail;
      if (denied || unavailable.has(messageId)) {
        updateStorage((ids) => denied ? [] : ids.filter((id) => id !== messageId));
        return;
      }
      if (receipts.has(messageId)) return;
      if (receipts.size >= receiptLimit) {
        const oldest = receipts.keys().next().value;
        if (oldest !== undefined) {
          window.clearTimeout(receipts.get(oldest)?.timer);
          receipts.delete(oldest);
        }
      }
      const receipt: Receipt = { progress: { kind: 'pending' } };
      receipts.set(messageId, receipt);
      if (snapshot) {
        updateStorage((ids) => [...ids, messageId]);
        publish();
        void poll(messageId, receipt);
      } else if (!snapshotInFlight && snapshotTimer === undefined) {
        void loadSnapshot();
      }
    }

    window.addEventListener(receiptEvent, onSubmitted);
    void loadSnapshot();
    return () => {
      current = false;
      clearTimers();
      stopFeed();
      window.removeEventListener(receiptEvent, onSubmitted);
      publishContractReviewRoster(sessionId, []);
    };
  }, [request, sessionId]);

  if (view?.request !== request || (!view.snapshot.cards.length && !view.progress.length)) return null;
  const { snapshot, progress, remove } = view;
  return (
    <section className="my-3 space-y-2" aria-label={t('contractReview.title')} data-testid="contract-review-timeline">
      {snapshot.cards.length > 0 && snapshot.coordinator && <p className="text-sm font-semibold text-text">{snapshot.coordinator}</p>}
      {progress.map(({ messageId, state }) => (
        <p
          key={messageId}
          role={state.kind === 'pending' ? 'status' : 'alert'}
          className={state.kind === 'pending' ? 'text-sm text-text-muted' : 'text-sm text-danger'}
          data-testid="chat-panel-contract-review-receipt"
          data-variant={messageId}
        >
          {state.kind === 'pending'
            ? t('contractReviewProgress.pending')
            : !state.scanned
              ? t('contractReviewProgress.failed')
              : state.page === null
                ? t('contractReviewProgress.pdfPageNoText')
                : t('contractReviewProgress.pdfPageNoTextAtPage', { page: state.page })}
        </p>
      ))}
      {snapshot.cards.map((card) => (
        <ReviewCard
          key={JSON.stringify([card.messageId, card.planId, card.rev])}
          card={card}
          sessionId={sessionId}
          request={request}
          onRemove={() => remove(card.messageId)}
        />
      ))}
      {snapshot.reports.map((card) => (
        <ContractReviewReport
          key={JSON.stringify([card.id, card.messageId, card.planId, card.planRev, card.digest])}
          card={card}
          coordinator={snapshot.coordinator}
          sessionId={sessionId}
          request={request}
        />
      ))}
      <NativeReviewSupplement
        cards={snapshot.supplements}
        sessionId={sessionId}
        request={view.requestSupplement}
        canReply={view.canReply}
        canShowReceipt={view.canShowSupplementReceipt}
      />
      {view.decisions.map(({ card, outcome }) => (
        <ContractReviewSupplementDecision
          key={card.key}
          card={card}
          outcome={outcome}
          decide={view.decideSupplement}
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
  const [edit, setEdit] = useState<PlanEdit | null>(null);
  const busy = useRef(false);
  const { messageId, planId } = card;
  const plan = state.kind === 'open' || state.kind === 'accepted' || state.kind === 'blocked' ? state.plan : null;
  const pending = state.kind === 'open' && state.pending;
  const failed = state.kind === 'open' && state.failed;
  const changes = state.kind === 'open' ? state.changes : undefined;
  const digest = plan?.digest;
  const validDigest = typeof digest === 'string' && digest.length === 64 && /^[0-9a-f]{64}$/.test(digest);
  const missingSpecialist = plan && (!plan.members.length || plan.members.some((member) => !member.selectedExpert));
  const regularAdditions = plan ? plan.additions.filter(({ specialty }) => !plan.pendingDecisions.has(specialty)) : [];
  const editedMember = edit && plan?.members.find((member) => member.specialty === edit.specialty);
  const pendingDecision = edit && plan?.pendingDecisions.has(edit.specialty);
  const editCandidates = editedMember?.candidates ?? (edit?.action === 'add'
    ? plan?.additions.find((addition) => addition.specialty === edit.specialty)?.candidates
    : undefined) ?? [];
  const reason = edit?.reason.trim() ?? '';
  const canRemove = editedMember ? !editedMember.requiredByPolicy : pendingDecision;
  const expertAction = editedMember && !pendingDecision ? 'choose' : 'add';
  const canSave = Boolean(edit && reason && (
    edit.action === 'remove' ? canRemove : edit.action === expertAction && editCandidates.includes(edit.expert)
  ));

  function specialtyLabel(specialty: string) {
    const key = specialtyKeys.get(specialty);
    return key ? t(key) : specialty;
  }

  function editLabel(action: EditAction, specialty: string) {
    const decision = plan?.pendingDecisions.has(specialty);
    const label = decision && action === 'add' ? 'include' : decision && action === 'remove' ? 'omit' : action;
    return t(`contractReview.edit.${label}`, { specialty: specialtyLabel(specialty) });
  }

  function handlePlanFailure(value: unknown): boolean {
    if (isUnavailable(value)) {
      onRemove();
      return true;
    }
    const result = record(value);
    if (isConflict(result?.code) || isConflict(record(result?.error)?.code)) {
      setEdit(null);
      setState({ kind: 'conflict' });
      return true;
    }
    return false;
  }

  async function openPlan() {
    if (busy.current || plan) return;
    busy.current = true;
    setState({ kind: 'loading' });
    try {
      const result = await request('contract_review.plan', { session_id: sessionId, messageId });
      if (!handlePlanFailure(result)) setState(readReadyPlan(result, card, card.rev));
    } catch (error) {
      if (!handlePlanFailure(error)) setState({ kind: 'error' });
    } finally {
      busy.current = false;
    }
  }

  function beginEdit(action: EditAction, specialty: string) {
    if (busy.current || state.kind !== 'open' || edit) return;
    const member = action === 'add' && state.plan.pendingDecisions.has(specialty)
      ? state.plan.members.find((member) => member.specialty === specialty)
      : undefined;
    const expert = member?.selectedExpert && member.candidates.includes(member.selectedExpert) ? member.selectedExpert : '';
    setState({ ...state, failed: undefined });
    setEdit({ action, specialty, expert, reason: '' });
  }

  async function saveEdit() {
    if (busy.current || state.kind !== 'open' || !edit || !canSave) return;
    busy.current = true;
    setState({ ...state, pending: 'revise', failed: undefined });
    try {
      const result = await request('contract_review.revise', {
        session_id: sessionId,
        messageId,
        planId,
        rev: state.plan.rev,
        action: edit.action,
        specialty: edit.specialty,
        reason,
        ...(edit.action !== 'remove' ? { expert: edit.expert } : {}),
      });
      if (handlePlanFailure(result)) return;
      if (record(result)?.status === 'plan_ready') {
        const next = readReadyPlan(result, card, state.plan.rev + 1);
        setEdit(null);
        // A write may have succeeded even if its reply cannot be used. Reopen before acting again.
        setState(next.kind === 'error' ? { kind: 'conflict' } : next);
      } else {
        setState({ ...state, pending: undefined, failed: 'revise' });
      }
    } catch (error) {
      if (!handlePlanFailure(error)) setState({ ...state, pending: undefined, failed: 'revise' });
    } finally {
      busy.current = false;
    }
  }

  function blockSelection(value: unknown, displayed: ReviewPlan): boolean {
    const reason = readSelectionBlock(value);
    if (!reason) return false;
    // The last displayed selection stays readable, but it is no longer actionable: only an
    // explicit refresh may replace it with an authoritative revision.
    setEdit(null);
    setState({ kind: 'blocked', plan: displayed, reason, refresh: 'idle' });
    return true;
  }

  async function confirmPlan() {
    if (busy.current || edit || state.kind !== 'open' || !state.confirmable || !validDigest || missingSpecialist) return;
    const displayed = state.plan;
    busy.current = true;
    setState({ ...state, pending: 'confirm', failed: undefined });
    try {
      const result = record(await request('contract_review.confirm', {
        session_id: sessionId, messageId, planId, rev: displayed.rev, digest,
      }));
      if (blockSelection(result, displayed)) return;
      if (handlePlanFailure(result)) return;
      if (result?.messageId === messageId && nonBlank(result.runId)) {
        setState({ kind: 'accepted', plan: displayed, runId: result.runId });
      } else {
        setState({ ...state, pending: undefined, failed: 'confirm' });
      }
    } catch (error) {
      if (blockSelection(error, displayed)) return;
      if (!handlePlanFailure(error)) setState({ ...state, pending: undefined, failed: 'confirm' });
    } finally {
      busy.current = false;
    }
  }

  async function refreshSelection() {
    if (busy.current || state.kind !== 'blocked' || state.refresh === 'pending') return;
    const displayed = state.plan;
    const reason = state.reason;
    busy.current = true;
    setState({ kind: 'blocked', plan: displayed, reason, refresh: 'pending' });
    try {
      const result = await request('contract_review.refresh', {
        session_id: sessionId, messageId, planId, rev: displayed.rev,
      });
      if (readSelectionBlock(result)) {
        // Still blocked by the selection, not by access: keep it retryable.
        setState({ kind: 'blocked', plan: displayed, reason, refresh: 'failed' });
        return;
      }
      if (isUnavailable(result)) {
        onRemove();
        return;
      }
      // A recovered linked revision is always newer than the blocked one; anything else is not
      // evidence that this selection advanced.
      const next = readReadyPlan(result, card, displayed.rev + 1);
      if (next.kind === 'open') {
        setState({
          kind: 'open',
          plan: next.plan,
          confirmable: next.confirmable,
          changes: readSelectionChanges(displayed, next.plan),
        });
        return;
      }
      // Never approve an unusable refresh reply: keep the old selection blocked for a safe retry.
      setState({ kind: 'blocked', plan: displayed, reason, refresh: 'failed' });
    } catch (error) {
      if (readSelectionBlock(error)) {
        setState({ kind: 'blocked', plan: displayed, reason, refresh: 'failed' });
        return;
      }
      if (isUnavailable(error)) {
        onRemove();
        return;
      }
      // The refresh protocol recovers an already committed revision, so retrying writes nothing new.
      setState({ kind: 'blocked', plan: displayed, reason, refresh: 'failed' });
    } finally {
      busy.current = false;
    }
  }

  function renderEditAction(action: EditAction, specialty: string) {
    return (
      <Button
        key={`${action}-${specialty}`}
        size="sm"
        variant="quiet"
        disabled={Boolean(edit || pending)}
        data-testid={`contract-review-${action}-${specialty}`}
        onClick={() => beginEdit(action, specialty)}
      >
        {editLabel(action, specialty)}
      </Button>
    );
  }

  function renderEvidence(evidence: ClauseEvidence[]) {
    return evidence.map(({ page, quote }, index) => (
      <blockquote key={index} className="mt-1 border-l-2 border-border pl-2 text-text-muted">
        {page !== null && <p>{t('contractReview.page', { page })}</p>}
        <p className="whitespace-pre-wrap">{quote}</p>
      </blockquote>
    ));
  }

  return (
    <article
      className="space-y-3 break-words rounded-lg border border-border bg-card p-3 text-sm text-card-foreground"
      data-testid="contract-review-card"
      data-variant={messageId}
    >
      <p className="text-text-muted" data-testid="contract-review-revision">
        {t('contractReview.revision', { rev: plan?.rev ?? card.rev })}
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
              {plan.members.map((member) => (
                <li key={member.specialty} data-testid="contract-review-specialist" data-variant={member.specialty}>
                  <p className="font-medium">
                    {specialtyLabel(member.specialty)}: {member.selectedExpert ?? t('contractReview.unassigned')}
                  </p>
                  {member.reason && <p className="whitespace-pre-wrap text-text-muted">{member.reason}</p>}
                  {renderEvidence(member.evidence)}
                  {state.kind === 'open' && (member.candidates.length > 0 || !member.requiredByPolicy) && (
                    <div className="mt-1 flex flex-wrap gap-2">
                      {member.candidates.length > 0 && renderEditAction(
                        plan.pendingDecisions.has(member.specialty) ? 'add' : 'choose',
                        member.specialty,
                      )}
                      {!member.requiredByPolicy && renderEditAction('remove', member.specialty)}
                    </div>
                  )}
                </li>
              ))}
              {state.kind === 'open' && [...plan.pendingDecisions]
                .filter(([specialty]) => !plan.members.some((member) => member.specialty === specialty))
                .map(([specialty, evidence]) => (
                  <li key={specialty}>
                    <p className="font-medium">{specialtyLabel(specialty)}</p>
                    {renderEvidence(evidence)}
                    <div className="mt-1 flex flex-wrap gap-2">
                      {plan.additions.some((addition) => addition.specialty === specialty) && renderEditAction('add', specialty)}
                      {renderEditAction('remove', specialty)}
                    </div>
                  </li>
                ))}
            </ul>
          </div>
          {state.kind === 'open' && regularAdditions.length > 0 && (
            <div className="flex flex-wrap gap-2">
              {regularAdditions.map(({ specialty }) => renderEditAction('add', specialty))}
            </div>
          )}
        </div>
      )}
      {state.kind === 'blocked' && (
        <div className="space-y-2" data-testid="contract-review-selection-blocked">
          <p className="text-warn" role="alert">
            {t(state.reason === 'stale' ? 'contractReview.selection.stale' : 'contractReview.selection.revoked')}
          </p>
          {state.refresh === 'failed' && (
            <p className="text-danger" role="alert" data-testid="contract-review-selection-refresh-error">
              {t('contractReview.selection.refreshFailed')}
            </p>
          )}
          <Button
            size="sm"
            loading={state.refresh === 'pending'}
            disabled={state.refresh === 'pending'}
            data-testid={`contract-review-refresh-${messageId}`}
            onClick={() => void refreshSelection()}
          >
            {t(state.refresh === 'failed' ? 'contractReview.selection.retry' : 'contractReview.selection.refresh')}
          </Button>
        </div>
      )}
      {changes && (
        <div
          className="space-y-1 rounded-lg border border-border p-3"
          role="status"
          data-testid="contract-review-selection-changes"
        >
          <p className="font-semibold">{t('contractReview.selection.changedTitle')}</p>
          {changes.catalogBefore !== null && changes.catalogAfter !== null && (
            <p>{t('contractReview.selection.catalog', { before: changes.catalogBefore, after: changes.catalogAfter })}</p>
          )}
          {changes.policyBefore !== null && changes.policyAfter !== null && (
            <p>{t('contractReview.selection.policy', { before: changes.policyBefore, after: changes.policyAfter })}</p>
          )}
          {changes.experts.map((changed) => (
            <div key={changed.specialty} data-testid="contract-review-selection-change" data-variant={changed.specialty}>
              {changed.beforeExpert === null && changed.afterExpert === null ? (
                <p className="font-medium">{specialtyLabel(changed.specialty)}</p>
              ) : (
                <p>
                  {t('contractReview.selection.expert', {
                    specialty: specialtyLabel(changed.specialty),
                    before: changed.beforeExpert ?? t('contractReview.unassigned'),
                    after: changed.afterExpert ?? t('contractReview.unassigned'),
                  })}
                </p>
              )}
              {changed.addedCandidates.length > 0 && (
                <p>{t('contractReview.selection.candidatesAdded', { candidates: changed.addedCandidates.join(', ') })}</p>
              )}
              {changed.removedCandidates.length > 0 && (
                <p>{t('contractReview.selection.candidatesRemoved', { candidates: changed.removedCandidates.join(', ') })}</p>
              )}
            </div>
          ))}
          {changes.addedSpecialties.length > 0 && (
            <p>
              {t('contractReview.selection.specialtyAdded', {
                specialties: changes.addedSpecialties.map(specialtyLabel).join(', '),
              })}
            </p>
          )}
          {changes.removedSpecialties.length > 0 && (
            <p>
              {t('contractReview.selection.specialtyRemoved', {
                specialties: changes.removedSpecialties.map(specialtyLabel).join(', '),
              })}
            </p>
          )}
        </div>
      )}
      {state.kind === 'open' && edit && (
        <form
          className="space-y-2 rounded-lg border border-border p-3"
          onSubmit={(event) => {
            event.preventDefault();
            void saveEdit();
          }}
        >
          <p className="font-semibold">{editLabel(edit.action, edit.specialty)}</p>
          {edit.action !== 'remove' && (
            <label className="flex flex-col gap-1">
              {t('contractReview.edit.expert')}
              <select
                className="max-w-full rounded-md border border-border bg-card p-2 text-card-foreground"
                required
                disabled={Boolean(pending)}
                value={edit.expert}
                data-testid="contract-review-edit-expert"
                onChange={(event) => {
                  const expert = event.currentTarget.value;
                  setEdit((current) => current && { ...current, expert });
                }}
              >
                <option value="" disabled>{t('contractReview.edit.selectExpert')}</option>
                {editCandidates.map((id) => <option key={id} value={id}>{id}</option>)}
              </select>
            </label>
          )}
          <label className="flex flex-col gap-1">
            {t('contractReview.edit.reason')}
            <Textarea
              required
              rows={3}
              value={edit.reason}
              disabled={Boolean(pending)}
              data-testid="contract-review-edit-reason"
              onChange={(reason) => setEdit((current) => current && { ...current, reason })}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <Button
              size="sm"
              variant="primary"
              type="submit"
              disabled={!canSave || Boolean(pending)}
              loading={pending === 'revise'}
              data-testid="contract-review-edit-save"
            >
              {t('contractReview.edit.save')}
            </Button>
            <Button
              size="sm"
              disabled={Boolean(pending)}
              onClick={() => {
                if (busy.current) return;
                setEdit(null);
                setState({ ...state, failed: undefined });
              }}
            >
              {t('contractReview.edit.cancel')}
            </Button>
          </div>
        </form>
      )}
      {state.kind === 'open' && (missingSpecialist || !validDigest || !state.confirmable) && (
        <p className="text-warn" role="status" data-testid="contract-review-blocked">
          {state.plan.pendingDecisions.size > 0
            ? t('contractReview.pendingDecisions')
            : missingSpecialist ? t('contractReview.missingSpecialist') : t('contractReview.invalidPlan')}
        </p>
      )}
      {state.kind === 'open' && state.confirmable && validDigest && !missingSpecialist && (
        <Button
          variant="primary"
          size="sm"
          loading={pending === 'confirm'}
          disabled={Boolean(edit || pending)}
          data-testid={`contract-review-confirm-${messageId}`}
          onClick={() => void confirmPlan()}
        >
          {t('contractReview.confirm')}
        </Button>
      )}
      {state.kind === 'accepted' && (
        <p role="status" data-testid="contract-review-run">{t('contractReview.accepted', { runId: state.runId })}</p>
      )}
      {(state.kind === 'conflict' || state.kind === 'error' || failed) && (
        <p className="text-danger" role="alert" data-testid="contract-review-error">
          {t(state.kind === 'conflict' ? 'contractReview.conflict' : failed === 'revise' ? 'contractReview.edit.error' : 'contractReview.error')}
        </p>
      )}
    </article>
  );
}
