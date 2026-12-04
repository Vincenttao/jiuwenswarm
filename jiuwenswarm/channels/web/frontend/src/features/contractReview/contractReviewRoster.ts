import { useCallback, useSyncExternalStore } from 'react';

export const reviewCoordinatorId = 'review-coordinator';

export type ReviewDispatchState =
  | 'pendingDispatch' | 'dispatching' | 'pendingVerification' | 'dispatchAccepted' | 'dispatchFailed';

export type ReviewMemberState =
  | Exclude<ReviewDispatchState, 'dispatchAccepted'>
  | 'delivered'
  | 'failed'
  | 'deliveryFailed'
  | 'inReview'
  | 'inputRequired'
  | 'pendingReview'
  | 'ownerReview'
  | 'pendingReconciliation';

type ReviewOperation = {
  operationKey: string;
  action: 'admit' | 'resume';
} & (
  | { state: 'dispatchAccepted'; taskId: string }
  | { state: Exclude<ReviewDispatchState, 'dispatchAccepted'>; taskId?: never }
);

type ReviewOpinion =
  | { state: 'ACCEPTED'; revision: number }
  | { state: 'PENDING_REVIEW'; revision: number }
  | { state: 'REJECTED'; revision: number; reasonCode?: string };

export type ContractReviewActivity = {
  attempt: number;
  memberState?: ReviewMemberState;
  operations: ReviewOperation[];
  opinion?: ReviewOpinion;
  /** Set only when the authorized activity explicitly marks this attempt as retryable. */
  retryable?: true;
};

export type ContractReviewRosterExpert = {
  kind: 'expert';
  key: string;
  messageId: string;
  planId: string;
  runId: string;
  memberId: string;
  specialty: string;
  expert: string;
  taskState: ReviewMemberState;
  activity?: ContractReviewActivity;
};

export type ContractReviewRosterMember =
  | { kind: 'coordinator'; key: typeof reviewCoordinatorId; displayName: string }
  | ContractReviewRosterExpert;

type Roster = readonly ContractReviewRosterMember[];
const emptyRoster: Roster = [];
const sessionRosters = new Map<string, Roster>();
const listeners = new Set<() => void>();

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function publishContractReviewRoster(sessionId: string, roster: Roster) {
  const previous = sessionRosters.get(sessionId);
  if (roster.length) {
    if (previous && JSON.stringify(previous) === JSON.stringify(roster)) return;
    sessionRosters.set(sessionId, roster);
  } else if (!sessionRosters.delete(sessionId)) {
    return;
  }
  for (const listener of listeners) listener();
}

export function useContractReviewRoster(sessionId?: string | null): Roster {
  const getSnapshot = useCallback(() => (sessionId && sessionRosters.get(sessionId)) || emptyRoster, [sessionId]);
  return useSyncExternalStore(subscribe, getSnapshot, () => emptyRoster);
}
