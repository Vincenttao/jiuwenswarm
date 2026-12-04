import { Fragment, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { MemberListItem } from '../../components/teamArea/MemberListItem';
import {
  useContractReviewRoster,
  type ContractReviewRosterExpert,
  type ContractReviewRosterMember,
} from './contractReviewRoster';

export function ContractReviewMembers({ sessionId }: { sessionId: string }) {
  const roster = useContractReviewRoster(sessionId);
  return roster.length ? <RosterList key={sessionId} roster={roster} /> : null;
}

function expertState({ activity, taskState }: ContractReviewRosterExpert) {
  return activity?.memberState ?? (activity && taskState === 'pendingDispatch' ? 'unknown' : taskState);
}

function ExpertDetails({ expert, showBatch = false }: { expert: ContractReviewRosterExpert; showBatch?: boolean }) {
  const { t } = useTranslation();
  const { activity } = expert;
  const opinion = activity?.opinion;

  return (
    <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
      {showBatch && (
        <>
          <dt className="text-text-muted">{t('contractReview.roster.batchId')}</dt>
          <dd>{expert.runId}</dd>
        </>
      )}
      <dt className="text-text-muted">{t('contractReview.roster.memberId')}</dt>
      <dd>{expert.memberId}</dd>
      <dt className="text-text-muted">{t('contractReview.edit.expert')}</dt>
      <dd>{expert.expert}</dd>
      <dt className="text-text-muted">{t('contractReview.roster.status')}</dt>
      <dd>{t(`contractReview.roster.${expertState(expert)}`)}</dd>
      {activity && (
        <>
          <dt className="text-text-muted">{t('contractReview.roster.attempt')}</dt>
          <dd>{activity.attempt}</dd>
          {activity.operations.map(({ operationKey, action, state, taskId }) => (
            <Fragment key={operationKey}>
              <dt className="text-text-muted">{t(`contractReview.roster.${action}`)}</dt>
              <dd>
                {t(`contractReview.roster.${state}`)}
                <div>{t('contractReview.roster.operationKey', { operationKey })}</div>
                {state === 'dispatchAccepted' && (
                  <div>{t('contractReview.roster.taskId', { taskId })}</div>
                )}
              </dd>
            </Fragment>
          ))}
        </>
      )}
      {opinion && (
        <>
          <dt className="text-text-muted">{t('contractReview.roster.opinion')}</dt>
          <dd>
            {opinion.state === 'ACCEPTED'
              ? t('contractReview.roster.opinionAccepted', { revision: opinion.revision })
              : opinion.state === 'PENDING_REVIEW'
                ? t('contractReview.roster.opinionPendingReview', { revision: opinion.revision })
                : opinion.reasonCode === 'CITATION_REJECTED'
                  ? t('contractReview.roster.opinionCitationRejected', { revision: opinion.revision })
                  : opinion.reasonCode
                    ? t('contractReview.roster.opinionRejectedWithReason', {
                        revision: opinion.revision,
                        reasonCode: opinion.reasonCode,
                      })
                    : t('contractReview.roster.opinionRejected', { revision: opinion.revision })}
          </dd>
        </>
      )}
    </dl>
  );
}

function CoordinatorDetails({ roster }: { roster: readonly ContractReviewRosterMember[] }) {
  const { t } = useTranslation();
  const batches = new Map<string, { runId: string; experts: ContractReviewRosterExpert[] }>();
  for (const member of roster) {
    if (member.kind !== 'expert') continue;
    const key = JSON.stringify([member.runId, member.messageId, member.planId]);
    const batch = batches.get(key);
    if (batch) batch.experts.push(member);
    else batches.set(key, { runId: member.runId, experts: [member] });
  }

  return (
    <>
      <p className="text-text-muted">{t('contractReview.roster.coordinator')}</p>
      {[...batches].map(([key, { runId, experts }]) => (
        <div key={key} className="space-y-2 border-t border-border pt-2">
          <h4 className="font-semibold">{t('contractReview.roster.batchId')}: {runId}</h4>
          {experts.map((expert) => (
            <Fragment key={expert.key}>
              <h5 className="font-medium">
                {t(`contractReview.specialty.${expert.specialty}`, { defaultValue: expert.specialty })}
              </h5>
              <ExpertDetails expert={expert} />
            </Fragment>
          ))}
        </div>
      ))}
    </>
  );
}

function RosterList({ roster }: { roster: readonly ContractReviewRosterMember[] }) {
  const { t } = useTranslation();
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const selected = roster.find((member) => member.key === selectedKey);
  useEffect(() => {
    if (selectedKey !== null && !selected) setSelectedKey(null);
  }, [selected, selectedKey]);

  function displayName(member: ContractReviewRosterMember) {
    return member.kind === 'coordinator'
      ? member.displayName
      : t(`contractReview.specialty.${member.specialty}`, { defaultValue: member.specialty });
  }

  return (
    <section aria-label={t('contractReview.roster.title')} data-testid="contract-review-members" className="space-y-2">
      {roster.map((member) => {
        const expert = member.kind === 'expert' ? member : null;
        return (
          <MemberListItem
            key={member.key}
            compact
            selected={member.key === selectedKey}
            onClick={() => setSelectedKey(member.key)}
            member={{
              id: member.key,
              member_id: expert ? `${expert.runId}:${expert.memberId}` : member.key,
              name: displayName(member),
              timestamp: 0,
              status: expert && expertState(expert) === 'pendingDispatch' ? 'unstarted' : 'unknown',
              agent_template: expert?.expert,
            }}
          />
        );
      })}
      {selected && (
        <div
          className="space-y-1 break-words rounded-md border border-border p-3 text-sm text-text"
          data-testid="contract-review-member-detail"
        >
          <h3 className="font-semibold">{displayName(selected)}</h3>
          {selected.kind === 'coordinator' ? (
            <CoordinatorDetails roster={roster} />
          ) : (
            <ExpertDetails expert={selected} showBatch />
          )}
        </div>
      )}
    </section>
  );
}
