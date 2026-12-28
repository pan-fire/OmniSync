'use client';

import { useState } from 'react';
import { AlertTriangle, KeyRound } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { RemoteWizard } from '@/components/config/wizard/remote-wizard';
import { useRemotes } from '@/hooks/use-remotes';
import { useTranslation } from '@/i18n';

interface SignInNoticeProps {
  /** Only this remote (a profile's page); every remote without it. */
  remoteName?: string;
}

/**
 * Remotes whose cloud sign-in has ended, each with a Reconnect button: the
 * syncs that use them fail until the user signs in again, so this belongs
 * where the failing syncs are seen, not only on the Remotes page.
 */
export function SignInNotice ({ remoteName }: SignInNoticeProps) {
  const { t } = useTranslation();
  const { data } = useRemotes();
  // Kept apart from the list: the remote leaves it once it is reconnected,
  // while the wizard still shows the connection test and the result.
  const [reconnect, setReconnect] = useState<{ name: string; providerId: string } | null>(null);

  const expired = (data ?? []).filter(
    (r) => r.auth_error && r.reconnectable && r.provider_id && (remoteName === undefined || r.name === remoteName)
  );

  return (
    <>
      {expired.map((r) => (
        <div
          key={r.name}
          role="alert"
          className="flex flex-wrap items-center gap-3 rounded-md border border-destructive/50 bg-destructive/10 p-3 text-sm"
          data-testid={`sign-in-notice-${r.name}`}
        >
          <AlertTriangle className="h-5 w-5 shrink-0 text-destructive" aria-hidden="true" />
          <div className="min-w-0 flex-1">
            <p className="font-medium">{t('remotes.reconnect.noticeTitle', { name: r.name })}</p>
            <p className="text-muted-foreground">{t('remotes.reconnect.noticeBody')}</p>
          </div>
          <Button size="sm" onClick={() => setReconnect({ name: r.name, providerId: r.provider_id! })}>
            <KeyRound className="h-3 w-3" aria-hidden="true" />
            {t('remotes.reconnect.button')}
          </Button>
        </div>
      ))}
      {reconnect && (
        <RemoteWizard open onOpenChange={(open) => { if (!open) setReconnect(null); }} reconnect={reconnect} />
      )}
    </>
  );
}
