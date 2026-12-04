export type ExecutionRequest = (method: string, params: Record<string, unknown>) => Promise<unknown>;

export type RunScope = { session_id: string; messageId: string; runId: string };
export type MemberScope = RunScope & { memberId: string };
export type AttemptScope = MemberScope & { attempt: number };
export type StepScope = AttemptScope & { seq: number };
export type EvidenceScope = StepScope & { ref: string };

type ExecutionScopes = {
  graph: RunScope;
  attempts: MemberScope;
  steps: AttemptScope & { after: number };
  step: StepScope;
  evidence: EvidenceScope;
};

export class ExecutionAccessError extends Error {}

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

const accessCodes = new Set([
  'NOT_FOUND', 'FORBIDDEN', 'PERMISSION_DENIED', 'ACCESS_DENIED', 'UNAUTHORIZED', 'AUTH_REQUIRED',
  'GONE', 'TOMBSTONED', 'SESSION_TOMBSTONED', 'CONTEXT_CHANGED', 'WS_DISCONNECTED', 'WS_NOT_READY',
]);

function unavailable(value: unknown): boolean {
  const error = record(value);
  return [error?.code, record(error?.error)?.code, record(error?.payload)?.code]
    .some((code) => typeof code === 'string' && accessCodes.has(code)) ||
    error?.status === 401 || error?.status === 403 || error?.status === 404 || error?.status === 410 ||
    error?.status === 'permission_denied' || error?.status === 'tombstoned';
}

export async function requestExecutionView<Method extends keyof ExecutionScopes>(
  request: ExecutionRequest,
  method: Method,
  scope: ExecutionScopes[Method],
): Promise<Record<string, unknown> | undefined> {
  let result: unknown;
  try {
    result = await request(`contract_review.${method}`, scope);
  } catch (error) {
    if (unavailable(error)) throw new ExecutionAccessError();
    return undefined;
  }
  const reply = record(result);
  const matches = (value: Record<string, unknown>) =>
    Object.entries(scope).every(([key, expected]) => value[key] === undefined || value[key] === expected) &&
    (value.sessionId === undefined || value.sessionId === scope.session_id);
  if (!reply || !matches(reply)) return undefined;
  if (unavailable(reply)) throw new ExecutionAccessError();
  if (reply.ok === false || reply.messageId !== scope.messageId || reply.runId !== scope.runId) return undefined;
  if ((method === 'step' || method === 'evidence') && isRedacted(reply)) return undefined;
  const view = record(reply.view);
  if (!view || !matches(view)) return undefined;
  if (unavailable(view)) throw new ExecutionAccessError();
  return view;
}

function isRedacted(view: Record<string, unknown>): boolean {
  return view.redacted !== undefined && view.redacted !== false;
}

const evidenceRefPattern = /^([A-Za-z0-9_-][A-Za-z0-9._-]{0,127})@[Vv]?([1-9][0-9]{0,9}):[pP]?([1-9][0-9]{0,9})$/;
const maxInt32 = 2_147_483_647;

export function parseEvidenceRef(ref: string) {
  const match = evidenceRefPattern.exec(ref);
  // JavaScript's $ can also match before a trailing newline.
  if (!match || match[0] !== ref) return undefined;
  const [, materialId, versionDigits, pageDigits] = match;
  const version = Number(versionDigits);
  const page = Number(pageDigits);
  if (version > maxInt32 || page > maxInt32) return undefined;
  return { materialId, version, page };
}

export function readEvidencePage(
  view: Record<string, unknown> | undefined,
  expected: NonNullable<ReturnType<typeof parseEvidenceRef>>,
) {
  if (!view || isRedacted(view) || view.materialId !== expected.materialId || view.version !== expected.version ||
      view.page !== expected.page || typeof view.text !== 'string') return undefined;
  return { ...expected, text: view.text };
}

function text(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value : undefined;
}

function textList(value: unknown): string[] {
  const refs = new Set<string>();
  if (Array.isArray(value)) {
    for (const item of value) {
      const ref = text(item);
      if (ref) refs.add(ref);
    }
  }
  return [...refs];
}

function sequence(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function positive(value: unknown): number | undefined {
  return sequence(value) || undefined;
}

type NodeKind = 'contract' | 'member' | 'report';
export type GraphNode = {
  id: string;
  kind: NodeKind;
  label?: string;
  bodyVersion?: string;
  state?: string;
  reason?: string;
  activeAttempt?: number;
  outstandingMemberIds?: string[];
};

export function readGraph(view: Record<string, unknown> | undefined, planId: string) {
  if (view?.planId !== planId || view.redacted === true || !Array.isArray(view.nodes) || !Array.isArray(view.edges)) {
    return undefined;
  }
  const nodes = new Map<string, GraphNode>();
  const bodyVersion = text(view.bodyVersion);
  for (const item of view.nodes) {
    const node = record(item);
    const id = text(node?.id);
    if (!id || !node || nodes.has(id)) continue;
    const { kind } = node;
    if (kind !== 'contract' && kind !== 'member' && kind !== 'report') continue;
    nodes.set(id, {
      id,
      kind,
      label: text(node.label),
      bodyVersion: text(node.bodyVersion) ?? (kind === 'contract' ? bodyVersion : undefined),
      state: text(node.state) ?? text(node.status),
      reason: kind === 'member' ? text(node.reason) : undefined,
      activeAttempt: positive(node.activeAttempt),
      outstandingMemberIds: Array.isArray(node.outstandingMemberIds) ? textList(node.outstandingMemberIds) : undefined,
    });
  }
  const edges = new Map<string, { from: GraphNode; to: GraphNode }>();
  for (const item of view.edges) {
    const edge = record(item);
    const from = typeof edge?.from === 'string' ? nodes.get(edge.from) : undefined;
    const to = typeof edge?.to === 'string' ? nodes.get(edge.to) : undefined;
    if (from && to) edges.set(JSON.stringify([from.id, to.id]), { from, to });
  }
  return { nodes, edges, rev: sequence(view.rev) };
}

export function readAttempts(view: Record<string, unknown> | undefined) {
  if (!view || view.redacted === true || !Array.isArray(view.attempts)) return undefined;
  const attempts = new Map<number, { attempt: number; syncState?: string; startedAt?: string }>();
  for (const item of view.attempts) {
    const details = record(item);
    const attempt = positive(details?.attempt);
    if (attempt) attempts.set(attempt, { attempt, syncState: text(details?.syncState), startedAt: text(details?.startedAt) });
  }
  const activeAttempt = positive(view.activeAttempt);
  return { activeAttempt, attempts: [...attempts.values()].sort((a, b) => a.attempt - b.attempt) };
}

export type StepEvent = {
  seq: number;
  redacted: boolean;
  kind?: string;
  phase?: string;
  toolName?: string;
};

function readEvent(item: Record<string, unknown> | undefined): StepEvent | undefined {
  const seq = positive(item?.seq);
  if (!item || !seq) return undefined;
  if (item.redacted !== undefined && item.redacted !== false) return { seq, redacted: true };
  return { seq, redacted: false, kind: text(item.kind), phase: text(item.phase), toolName: text(item.toolName) };
}

export function readSteps(view: Record<string, unknown> | undefined, after: number) {
  if (!view || view.redacted === true || !Array.isArray(view.events)) return undefined;
  const events = new Map<number, StepEvent>();
  for (const item of view.events) {
    const event = readEvent(record(item));
    if (!event || event.seq <= after || events.get(event.seq)?.redacted) continue;
    events.set(event.seq, event);
  }
  const nextCursor = sequence(view.nextCursor);
  return {
    syncState: text(view.syncState),
    sourceHighSeq: sequence(view.sourceHighSeq),
    contiguousSeq: sequence(view.contiguousSeq),
    finalSeq: sequence(view.finalSeq),
    nextCursor: view.hasMore === true && nextCursor !== undefined && nextCursor > after ? nextCursor : undefined,
    events: [...events.values()].sort((a, b) => a.seq - b.seq),
  };
}

export function readStep(view: Record<string, unknown> | undefined, seq: number) {
  const event = readEvent(view);
  if (!event || event.seq !== seq) return undefined;
  return {
    ...event,
    occurredAt: event.redacted ? undefined : text(view?.occurredAt),
    safeError: event.redacted ? undefined : text(view?.safeError),
    inputRefs: event.redacted ? [] : textList(view?.inputRefs),
    outputRefs: event.redacted ? [] : textList(view?.outputRefs),
  };
}
