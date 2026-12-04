import type { ReviewRequest } from './contractReviewPdf';

export const feedPageLimit = 64;
export const feedWaitMs = 1500;

// A server that answers immediately with nothing new must not spin this loop.
const idleDelayMs = 120;
// The first unusable batch is re-read from the last contiguous cursor before anything applies.
const repairDelayMs = 40;
const retryDelayMs = 1000;

export type FeedEntityKind = 'card' | 'member' | 'task';

export interface FeedEntity {
  kind: FeedEntityKind;
  entity_id: string;
  version: number;
  sequence: number;
  payload: Record<string, unknown>;
}

export interface FeedSnapshot {
  viewTag: string;
  // Highest sequence the entity set is complete through. A server snapshot uses its watermark; a
  // persisted batch snapshot keeps the applied cursor so a restart cannot skip undelivered events.
  highSequence: number;
  cards: FeedEntity[];
  members: FeedEntity[];
  tasks: FeedEntity[];
}

export interface FeedBatch {
  kind: 'batch';
  after: number;
  nextSequence: number;
  highSequence: number;
  entities: FeedEntity[];
}

export type FeedReply = FeedBatch | { kind: 'reset' };

export interface FeedOptions {
  request: ReviewRequest;
  sessionId: string;
  live: () => boolean;
  snapshot: () => FeedSnapshot | null;
  unavailable: (value: unknown) => boolean;
  applied: (snapshot: FeedSnapshot) => void;
  reset: () => void;
  denied: () => void;
}

export interface ContractReviewFeed {
  stop: () => void;
}

const viewTagPattern = /^[0-9a-f]{64}$/;
const entityLists = [['card', 'cards'], ['member', 'members'], ['task', 'tasks']] as const;
const entityFields = { card: 'cards', member: 'members', task: 'tasks' } as const;

function record(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

function count(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

function positive(value: unknown): number | undefined {
  return count(value) || undefined;
}

function nonBlank(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

function readViewTag(value: unknown): string | undefined {
  return typeof value === 'string' && viewTagPattern.test(value) ? value : undefined;
}

function readFeedEntity(value: unknown): FeedEntity | undefined {
  const entity = record(value);
  const payload = record(entity?.payload);
  const id = entity?.entity_id;
  const kind = entity?.kind;
  const version = positive(entity?.version);
  const sequence = positive(entity?.sequence);
  if (!payload || !nonBlank(id) || version === undefined || sequence === undefined) return undefined;
  if (kind !== 'card' && kind !== 'member' && kind !== 'task') return undefined;
  return { kind, entity_id: id, version, sequence, payload };
}

/** Reads a tagged public snapshot. An untagged or malformed tag keeps the legacy poll in charge. */
export function readFeedSnapshot(value: unknown): FeedSnapshot | undefined {
  const snapshot = record(value);
  const viewTag = readViewTag(snapshot?.viewTag);
  const highSequence = count(snapshot?.highSequence);
  if (!snapshot || !viewTag || highSequence === undefined) return undefined;
  const feed: FeedSnapshot = { viewTag, highSequence, cards: [], members: [], tasks: [] };
  for (const [kind, field] of entityLists) {
    const list = snapshot[field];
    if (!Array.isArray(list)) continue;
    for (const item of list) {
      const entity = readFeedEntity(item);
      if (entity?.kind === kind) feed[field].push(entity);
    }
  }
  return feed;
}

function entityKey({ kind, entity_id: id }: FeedEntity): string {
  return `${kind}:${id}`;
}

function feedEntities(snapshot: FeedSnapshot): Map<string, FeedEntity> {
  const entities = new Map<string, FeedEntity>();
  for (const [kind, field] of entityLists) {
    for (const entity of snapshot[field]) {
      if (entity.kind !== kind) continue;
      const key = entityKey(entity);
      const previous = entities.get(key);
      if (!previous || entity.version >= previous.version) entities.set(key, entity);
    }
  }
  return entities;
}

function feedSnapshot(viewTag: string, highSequence: number, entities: Map<string, FeedEntity>): FeedSnapshot {
  const snapshot: FeedSnapshot = { viewTag, highSequence, cards: [], members: [], tasks: [] };
  for (const entity of entities.values()) snapshot[entityFields[entity.kind]].push(entity);
  return snapshot;
}

/**
 * Accepts only the cursor the caller asked for, with exactly contiguous delivery sequences, so a gap
 * can never be half applied. A changed tag resets the whole subscription instead of repairing it.
 */
export function readFeedReply(
  value: unknown,
  expected: { after: number; viewTag: string },
): FeedReply | undefined {
  const reply = record(value);
  if (!reply) return undefined;
  if (reply.resetRequired === true || readViewTag(reply.viewTag) !== expected.viewTag) return { kind: 'reset' };
  if (reply.after !== expected.after) return undefined;
  const nextSequence = count(reply.nextSequence);
  const highSequence = count(reply.highSequence);
  if (!Array.isArray(reply.events) || nextSequence === undefined || highSequence === undefined ||
      nextSequence < expected.after || highSequence < nextSequence) {
    return undefined;
  }
  const entities: FeedEntity[] = [];
  let sequence = expected.after;
  for (const item of reply.events) {
    const event = record(item);
    if (!event || count(event.sequence) !== sequence + 1) return undefined;
    sequence += 1;
    // An entry without an entity still occupies its place in the ordered stream.
    if (event.entity === undefined || event.entity === null) continue;
    const entity = readFeedEntity(event.entity);
    // Gateway stamps a delivered entity with the sequence of its own event.
    if (!entity || entity.sequence !== sequence) return undefined;
    entities.push(entity);
  }
  if (sequence !== nextSequence) return undefined;
  return { kind: 'batch', after: expected.after, nextSequence, highSequence, entities };
}

/**
 * Long-polls `contract_review.events` with one request in flight, applying whole batches only.
 * The caller keeps the snapshot and restarts this loop whenever a fresh snapshot replaces the cursor.
 */
export function startContractReviewFeed(options: FeedOptions): ContractReviewFeed {
  const first = options.snapshot();
  let stopped = false;
  let timer: number | undefined;
  let token: object | null = null;
  const viewTag = first?.viewTag ?? '';
  let cursor = first?.highSequence ?? 0;
  let entities = first ? feedEntities(first) : new Map<string, FeedEntity>();
  let repair = false;

  function stop() {
    stopped = true;
    token = null;
    window.clearTimeout(timer);
    timer = undefined;
  }

  if (!first) return { stop };

  function live() {
    return !stopped && options.live();
  }

  function schedule(delay: number) {
    if (!live()) return;
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      timer = undefined;
      void step();
    }, delay);
  }

  async function step() {
    if (!live()) return;
    const mine = {};
    token = mine;
    let reply: unknown;
    let failure: unknown;
    let failed = false;
    try {
      reply = await options.request('contract_review.events', {
        session_id: options.sessionId,
        after: cursor,
        limit: feedPageLimit,
        viewTag,
        waitMs: feedWaitMs,
      });
    } catch (error) {
      failure = error;
      failed = true;
    }
    // Replies that outlived their subscription or their session identity are dropped unread.
    if (token !== mine || !live()) return;
    token = null;
    if (failed) {
      if (options.unavailable(failure)) {
        stop();
        options.denied();
        return;
      }
      schedule(retryDelayMs);
      return;
    }
    if (options.unavailable(reply)) {
      stop();
      options.denied();
      return;
    }
    const outcome = readFeedReply(reply, { after: cursor, viewTag });
    if (outcome?.kind === 'reset') {
      stop();
      options.reset();
      return;
    }
    if (!outcome) {
      if (repair) {
        stop();
        options.reset();
        return;
      }
      repair = true;
      schedule(repairDelayMs);
      return;
    }
    const committed = options.snapshot();
    if (!live() || !committed || committed.viewTag !== viewTag) {
      stop();
      return;
    }
    for (const entity of outcome.entities) {
      const key = entityKey(entity);
      const previous = entities.get(key);
      // A delta may never move an entity backwards; the newest verified version wins.
      if (previous && entity.version <= previous.version) continue;
      entities.set(key, entity);
    }
    cursor = outcome.nextSequence;
    repair = false;
    // Persist the applied cursor, not the server head: a restart from this snapshot must not skip
    // events the server already published but this subscription never received.
    options.applied(feedSnapshot(viewTag, cursor, entities));
    // Progress keeps draining; an empty immediate reply waits so it cannot become a busy loop.
    schedule(outcome.nextSequence > outcome.after ? 0 : idleDelayMs);
  }

  schedule(0);
  return { stop };
}
