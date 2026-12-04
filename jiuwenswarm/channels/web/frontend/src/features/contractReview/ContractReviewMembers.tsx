import { useEffect, useState, type ComponentProps, type ComponentType } from 'react';
import { useTranslation } from 'react-i18next';
import type { MemberListItem } from '../../components/teamArea/MemberListItem';
import { Button } from '../../components/ui/Button/Button';
import { useContractReviewRoster, type ContractReviewRosterMember } from './contractReviewRoster';

type MemberRowProps = Pick<ComponentProps<typeof MemberListItem>, 'member' | 'selected' | 'compact' | 'onClick'>;
type MemberRowComponent = ComponentType<MemberRowProps>;

// Standalone use does not need the team runtime and avatar queries of the native row.
function ReviewMemberButton({ member, selected, onClick }: MemberRowProps) {
  return (
    <Button
      size="sm"
      variant="quiet"
      aria-pressed={selected}
      onClick={onClick}
      data-testid="team-area-member-item"
      data-variant={member.member_id}
    >
      {member.name}
    </Button>
  );
}

export function ContractReviewMembers({ sessionId, MemberRow = ReviewMemberButton }: {
  sessionId: string;
  MemberRow?: MemberRowComponent;
}) {
  const roster = useContractReviewRoster(sessionId);
  return roster.length ? <RosterList key={sessionId} roster={roster} MemberRow={MemberRow} /> : null;
}

function RosterList({ roster, MemberRow }: {
  roster: readonly ContractReviewRosterMember[];
  MemberRow: MemberRowComponent;
}) {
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

  const details = selected?.kind === 'expert' ? [
    [t('contractReview.roster.status'), t('contractReview.roster.pendingDispatch')],
    [t('contractReview.roster.batchId'), selected.runId],
    [t('contractReview.roster.memberId'), selected.memberId],
    [t('contractReview.edit.expert'), selected.expert],
  ] : [];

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
              status: expert ? 'unstarted' : 'unknown',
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
            <p className="text-text-muted">{t('contractReview.roster.coordinator')}</p>
          ) : (
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
              {details.map(([label, value]) => (
                <div key={label} className="contents">
                  <dt className="text-text-muted">{label}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
      )}
    </section>
  );
}
