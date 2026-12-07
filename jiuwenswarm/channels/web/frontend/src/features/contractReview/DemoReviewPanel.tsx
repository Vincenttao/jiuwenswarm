import { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '../../components/ui/Button/Button';
import { Dialog } from '../../components/ui/Dialog/Dialog';

export function DemoReviewPanel() {
  const { t } = useTranslation();
  const titleId = useId();
  const [open, setOpen] = useState(false);
  const title = t('contractReview.demoPanel');
  return (
    <>
      <Button size="sm" variant="quiet" data-testid="contract-review-demo-open" onClick={() => setOpen(true)}>
        {title}
      </Button>
      {open && (
        <Dialog open titleId={titleId} onCancel={() => setOpen(false)}>
          <header className="flex items-center justify-between px-4 py-2">
            <strong id={titleId} data-testid="contract-review-demo-title">{title}</strong>
            <Button size="sm" variant="quiet" data-testid="contract-review-demo-close" onClick={() => setOpen(false)}>
              {t('contractReview.closeDemo')}
            </Button>
          </header>
          <iframe
            title={title}
            data-testid="contract-review-demo-frame"
            style={{ width: '100%', height: 'min(68vh, 640px)', border: 0 }}
            src={`http://${window.location.hostname}:19082/`}
          />
        </Dialog>
      )}
    </>
  );
}
