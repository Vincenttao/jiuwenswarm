import { Fragment, useId, useLayoutEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { MemberListItem } from '../../components/teamArea/MemberListItem';
import { Button } from '../../components/ui/Button/Button';
import { webRequest } from '../../services/webClient';
import { ContractReviewExecution } from './ContractReviewExecution';
import { ContractReviewMemberRetry } from './ContractReviewMemberRetry';
import { ContractReviewOpinion } from './ContractReviewOpinion';
import { ContractReviewOpinionConflicts } from './ContractReviewOpinionConflicts';
import type { ExecutionRequest } from './contractReviewExecutionModel';
import {
  useContractReviewRoster,
  type ContractReviewRosterExpert,
  type ContractReviewRosterMember,
} from './contractReviewRoster';

export function ContractReviewMembers({ sessionId, request = webRequest }: {
  sessionId: string;
  request?: ExecutionRequest;
}) {
  const roster = useContractReviewRoster(sessionId);
  return roster.length ? <RosterList key={sessionId} sessionId={sessionId} roster={roster} request={request} /> : null;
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

/**
 * The opinion reader is offered only for the expert's current accepted artifact; pending and
 * rejected revisions have no fetchable opinion body.
 */
function AcceptedOpinion({ expert, sessionId, request }: {
  expert: ContractReviewRosterExpert;
  sessionId: string;
  request: ExecutionRequest;
}) {
  const { t } = useTranslation();
  const detailsId = useId();
  const [open, setOpen] = useState(false);
  const { activity } = expert;
  const opinion = activity?.opinion;
  const attempt = activity?.attempt;
  if (!opinion || opinion.state !== 'ACCEPTED' || attempt === undefined) return null;

  return (
    <div className="space-y-1">
      <Button size="sm" aria-expanded={open} aria-controls={open ? detailsId : undefined}
        data-testid="contract-review-open-opinion" onClick={() => setOpen(!open)}>
        {t(`contractReview.opinion.${open ? 'close' : 'open'}`)}
      </Button>
      {open && (
        <ContractReviewOpinion
          id={detailsId}
          request={request}
          scope={{
            sessionId,
            messageId: expert.messageId,
            runId: expert.runId,
            memberId: expert.memberId,
            expert: expert.expert,
            attempt,
            revision: opinion.revision,
          }}
        />
      )}
    </div>
  );
}

function batchKey({ runId, messageId, planId }: ContractReviewRosterExpert) {
  return JSON.stringify([runId, messageId, planId]);
}

function CoordinatorDetails({ roster, renderGraph }: {
  roster: readonly ContractReviewRosterMember[];
  renderGraph: (expert: ContractReviewRosterExpert) => ReactNode;
}) {
  const { t } = useTranslation();
  const batches = new Map<string, ContractReviewRosterExpert[]>();
  for (const member of roster) {
    if (member.kind !== 'expert') continue;
    const key = batchKey(member);
    const experts = batches.get(key);
    if (experts) experts.push(member);
    else batches.set(key, [member]);
  }

  return (
    <>
      <p className="text-text-muted">{t('contractReview.roster.coordinator')}</p>
      {[...batches].map(([key, experts]) => (
        <div key={key} className="space-y-2 border-t border-border pt-2">
          <h4 className="font-semibold">{t('contractReview.roster.batchId')}: {experts[0].runId}</h4>
          {renderGraph(experts[0])}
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

function RosterList({ sessionId, roster, request }: {
  sessionId: string;
  roster: readonly ContractReviewRosterMember[];
  request: ExecutionRequest;
}) {
  const { t } = useTranslation();
  const graphId = useId();
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [openBatch, setOpenBatch] = useState<{ key: string; request: ExecutionRequest } | null>(null);
  const selected = roster.find((member) => member.key === selectedKey);
  useLayoutEffect(() => {
    if (selectedKey !== null && !selected) setSelectedKey(null);
    if (openBatch && (!selected || openBatch.request !== request ||
      !roster.some((member) => member.kind === 'expert' && batchKey(member) === openBatch.key))) {
      setOpenBatch(null);
    }
  }, [openBatch, request, roster, selected, selectedKey]);

  function displayName(member: ContractReviewRosterMember) {
    return member.kind === 'coordinator'
      ? member.displayName
      : t(`contractReview.specialty.${member.specialty}`, { defaultValue: member.specialty });
  }

  function renderGraph(expert: ContractReviewRosterExpert) {
    const key = batchKey(expert);
    const open = openBatch?.key === key && openBatch.request === request;
    return (
      <div className="space-y-2">
        <Button size="sm" aria-expanded={open} aria-controls={open ? graphId : undefined}
          data-testid={`contract-review-open-graph-${expert.runId}`}
          onClick={() => setOpenBatch(open ? null : { key, request })}>
          {t(`contractReview.execution.${open ? 'close' : 'open'}`, { runId: expert.runId })}
        </Button>
        {open && (
          <ContractReviewExecution key={key} id={graphId} sessionId={sessionId} request={request}
            messageId={expert.messageId} runId={expert.runId} planId={expert.planId} />
        )}
      </div>
    );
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
            onClick={() => {
              if (member.key !== selectedKey) setOpenBatch(null);
              setSelectedKey(member.key);
            }}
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
            <CoordinatorDetails roster={roster} renderGraph={renderGraph} />
          ) : (
            <>
              <ExpertDetails expert={selected} showBatch />
              <AcceptedOpinion
                key={JSON.stringify([selected.key, selected.activity?.attempt, selected.activity?.opinion])}
                expert={selected}
                sessionId={sessionId}
                request={request}
              />
              {/* Only a pending owner review needs both signed opinions; the key drops stale reads. */}
              <ContractReviewOpinionConflicts
                key={JSON.stringify([
                  'conflicts', sessionId, selected.messageId, selected.runId, selected.memberId,
                  selected.activity?.attempt, selected.activity?.opinion?.revision,
                  selected.activity?.opinion?.state,
                ])}
                sessionId={sessionId}
                expert={selected}
                request={request}
              />
              {/* The drawer only retries the attempt the roster currently reports as failed. */}
              <ContractReviewMemberRetry
                key={JSON.stringify([
                  selected.key, selected.messageId, selected.runId, selected.memberId,
                  selected.activity?.attempt, selected.activity?.memberState, selected.activity?.retryable,
                ])}
                sessionId={sessionId}
                expert={selected}
                request={request}
              />
              {renderGraph(selected)}
            </>
          )}
        </div>
      )}
    </section>
  );
}
