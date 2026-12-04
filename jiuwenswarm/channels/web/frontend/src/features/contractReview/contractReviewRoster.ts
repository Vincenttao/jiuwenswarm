import { useCallback, useSyncExternalStore } from 'react';

export const reviewCoordinatorId = 'review-coordinator';

type ReviewExpert = {
  kind: 'expert';
  key: string;
  messageId: string;
  planId: string;
  runId: string;
  memberId: string;
  specialty: string;
  expert: string;
};

export type ContractReviewRosterMember =
  | { kind: 'coordinator'; key: typeof reviewCoordinatorId; displayName: string }
  | ReviewExpert;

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
