/**
 * Settings › Security (DESIGN §10.8): password, two-factor, recovery codes, the Telegram
 * recovery chat and -- ADR-0035 -- the email address, the channel security messages go to,
 * and sign-in alerts. Every request is one M1's Account page already sent; what changed is the
 * presentation: one card per control, forms in dialogs, a confirmation before regenerating
 * codes (UI-16), and new codes in a dialog that stays until "I have saved these" (E25).
 *
 * The server is the judge of every rule (F8): the password checklist only shows what can be
 * seen as you type, and a refusal comes back under its field.
 */

import { useEffect, useState } from 'react';
import {
  changePassword,
  confirmTelegramVerification,
  regenerateRecoveryCodes,
  startEmailVerification,
  startTelegramVerification,
  updatePreferences,
  type RecoveryChannel,
} from '@/api/auth';
import { fieldMessage, type ApiError } from '@/api/client';
import { PasswordRules } from '@/components/PasswordRules';
import { RecoveryCodes } from '@/components/RecoveryCodes';
import {
  Alert,
  Badge,
  Button,
  Card,
  Dialog,
  ErrorNotice,
  Field,
  SegmentedControl,
  SettingRow,
  Switch,
  toast,
} from '@/components/ui';
import { ShownOnceDialog } from '@/pages/settings/dialogs';
import { useSession } from '@/session';

const CODE_COUNT = 10;
const LOW_CODES_WARNING = 3;
const MIN_PASSWORD = 12;

export default function SecurityPage(): React.JSX.Element {
  return (
    <div className="stack">
      <Card title="Sign-in" description="What you sign in with: both are required.">
        <PasswordRow />
        <TwoFactorRow />
      </Card>
      <Card
        title="Account recovery"
        description="How you get back in if you lose your password or your authenticator."
      >
        <RecoveryCodesRow />
        <TelegramRow />
        <EmailRow />
      </Card>
      <Card
        title="Where security messages go"
        description="Reset links, and sign-in alerts if you turn them on. Only a verified channel can be chosen."
      >
        <ChannelRow />
        <SigninAlertsRow />
      </Card>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Password
// ---------------------------------------------------------------------------

function PasswordRow(): React.JSX.Element {
  const [open, setOpen] = useState(false);
  return (
    <>
      <SettingRow
        title="Password"
        description={`At least ${String(MIN_PASSWORD)} characters. Changing it signs out every other session.`}
      >
        <Button
          variant="secondary"
          onClick={() => {
            setOpen(true);
          }}
        >
          Change password…
        </Button>
      </SettingRow>
      <PasswordDialog
        open={open}
        onClose={() => {
          setOpen(false);
        }}
      />
    </>
  );
}

function PasswordDialog({
  open,
  onClose,
}: {
  readonly open: boolean;
  readonly onClose: () => void;
}): React.JSX.Element {
  const { me, onRefresh } = useSession();
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [repeat, setRepeat] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [mismatch, setMismatch] = useState<string | null>(null);

  const reset = (): void => {
    setCurrent('');
    setNext('');
    setRepeat('');
    setError(null);
    setMismatch(null);
  };

  async function submit(): Promise<void> {
    setMismatch(null);
    if (next !== repeat) {
      setMismatch('The two passwords do not match.');
      return;
    }
    setBusy(true);
    setError(null);
    const result = await changePassword(me.csrf_token, current, next);
    setBusy(false);
    if (!result.ok) {
      setError(result.error);
      return;
    }
    reset();
    onClose();
    toast('Password changed. Every other session was signed out.');
    onRefresh();
  }

  const fieldErrors = new Set(error?.fields.map((f) => f.field) ?? []);
  return (
    <Dialog
      open={open}
      size="sm"
      title="Change password"
      dismissible={false}
      onClose={() => {
        reset();
        onClose();
      }}
    >
      <form
        className="stack"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <Field
          label="Current password"
          type="password"
          autoComplete="current-password"
          value={current}
          onChange={setCurrent}
          revealable
          autoFocus
          error={fieldMessage(error, 'current_password')}
        />
        <Field
          label="New password"
          type="password"
          autoComplete="new-password"
          value={next}
          onChange={setNext}
          revealable
          error={fieldMessage(error, 'new_password')}
          after={<PasswordRules password={next} repeat={repeat} />}
        />
        <Field
          label="Repeat new password"
          type="password"
          autoComplete="new-password"
          value={repeat}
          onChange={setRepeat}
          revealable
          error={mismatch}
        />
        {error !== null && fieldErrors.size === 0 && <ErrorNotice error={error} />}
        <div className="dialog__actions">
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => {
              reset();
              onClose();
            }}
          >
            Cancel
          </Button>
          <Button variant="primary" type="submit" busy={busy} busyLabel="Changing…">
            Change password
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

// ---------------------------------------------------------------------------
// Two-factor
// ---------------------------------------------------------------------------

function TwoFactorRow(): React.JSX.Element {
  const { me } = useSession();
  return (
    <SettingRow
      title="Authenticator app"
      description="Every admin signs in with a code from an authenticator app. It is required, so it cannot be turned off."
    >
      {me.totp_enrolled ? (
        <Badge tone="ok">Enabled</Badge>
      ) : (
        <Badge tone="warn">Not enrolled</Badge>
      )}
    </SettingRow>
  );
}

// ---------------------------------------------------------------------------
// Recovery codes
// ---------------------------------------------------------------------------

function RecoveryCodesRow(): React.JSX.Element {
  const { me, onRefresh } = useSession();
  const [confirming, setConfirming] = useState(false);
  const [fresh, setFresh] = useState<readonly string[] | null>(null);
  const left = me.recovery_codes_remaining;

  return (
    <>
      {left <= LOW_CODES_WARNING && (
        <Alert tone="warn" title={`${String(left)} left`}>
          Regenerate now, rather than when you need one.
        </Alert>
      )}
      <SettingRow
        title="Recovery codes"
        description={
          <>
            {String(left)} of {String(CODE_COUNT)} unused. Each signs you in once, without your
            authenticator.
            <span className="code-meter" aria-hidden="true">
              {Array.from({ length: CODE_COUNT }, (_, i) => (
                <span key={i} className={i < left ? 'is-left' : undefined} />
              ))}
            </span>
          </>
        }
      >
        <Button
          variant="danger"
          onClick={() => {
            setConfirming(true);
          }}
        >
          Regenerate…
        </Button>
      </SettingRow>

      <RegenerateDialog
        open={confirming}
        left={left}
        onClose={() => {
          setConfirming(false);
        }}
        onDone={(codes) => {
          setConfirming(false);
          setFresh(codes);
          onRefresh();
        }}
      />

      <ShownOnceDialog
        open={fresh !== null}
        title="Your new recovery codes"
        warning="The previous set no longer works. These are shown only now: save them before you close this."
        savedLabel="I have saved these codes"
        onDone={() => {
          setFresh(null);
          toast('New recovery codes saved.');
        }}
      >
        {fresh !== null && <RecoveryCodes codes={fresh} />}
      </ShownOnceDialog>
    </>
  );
}

/**
 * Asks for both factors again before minting codes (ERRORS E100): each code signs in without
 * either, so the session alone is not enough. A wrong pair names neither factor.
 */
function RegenerateDialog({
  open,
  left,
  onClose,
  onDone,
}: {
  readonly open: boolean;
  readonly left: number;
  readonly onClose: () => void;
  readonly onDone: (codes: readonly string[]) => void;
}): React.JSX.Element {
  const { me } = useSession();
  const [password, setPassword] = useState('');
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  const reset = (): void => {
    setPassword('');
    setCode('');
    setError(null);
  };

  async function submit(): Promise<void> {
    setBusy(true);
    setError(null);
    const result = await regenerateRecoveryCodes(me.csrf_token, password, code.trim());
    setBusy(false);
    if (!result.ok) {
      setCode('');
      setError(result.error);
      return;
    }
    reset();
    onDone(result.data);
  }

  return (
    <Dialog
      open={open}
      size="sm"
      title="Regenerate recovery codes?"
      dismissible={!busy}
      onClose={() => {
        reset();
        onClose();
      }}
    >
      <form
        className="stack"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <p>
          Your {String(left)} unused code{left === 1 ? '' : 's'} stop working immediately. You will
          be shown ten new ones, once. Confirm it is you: each code signs in without your password
          or authenticator.
        </p>
        <Field
          label="Current password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={setPassword}
          revealable
          autoFocus
          error={fieldMessage(error, 'current_password')}
        />
        <Field
          label="Authenticator code"
          autoComplete="one-time-code"
          inputMode="numeric"
          maxLength={10}
          mono
          value={code}
          onChange={setCode}
          error={fieldMessage(error, 'code')}
        />
        {error !== null && <ErrorNotice error={error} />}
        <div className="dialog__actions">
          <Button
            variant="ghost"
            disabled={busy}
            onClick={() => {
              reset();
              onClose();
            }}
          >
            Cancel
          </Button>
          <Button variant="danger" type="submit" busy={busy} busyLabel="Generating…">
            Regenerate
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

// ---------------------------------------------------------------------------
// Telegram
// ---------------------------------------------------------------------------

function TelegramRow(): React.JSX.Element {
  const { me } = useSession();
  const [open, setOpen] = useState(false);
  return (
    <>
      <SettingRow
        title="Telegram recovery chat"
        description={
          me.telegram_verified
            ? 'Password reset links are sent to your verified chat. Verifying another replaces it.'
            : 'Not set up. Without it you cannot reset your password from the sign-in page; your recovery codes and the server CLI remain.'
        }
      >
        <span className="setting-row__actions">
          {me.telegram_verified ? (
            <Badge tone="ok">Verified</Badge>
          ) : (
            <Badge tone="warn">Not verified</Badge>
          )}
          <Button
            variant="secondary"
            onClick={() => {
              setOpen(true);
            }}
          >
            {me.telegram_verified ? 'Change chat…' : 'Set up…'}
          </Button>
        </span>
      </SettingRow>
      <TelegramDialog
        open={open}
        onClose={() => {
          setOpen(false);
        }}
      />
    </>
  );
}

function TelegramDialog({
  open,
  onClose,
}: {
  readonly open: boolean;
  readonly onClose: () => void;
}): React.JSX.Element {
  const { me, onRefresh } = useSession();
  const [chatId, setChatId] = useState('');
  const [code, setCode] = useState('');
  const [step, setStep] = useState<1 | 2>(1);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [invalid, setInvalid] = useState<string | null>(null);

  // A new step replaces the form, and the focused button with it: put focus on its field.
  useEffect(() => {
    if (open) document.querySelector<HTMLElement>('dialog[open] [data-autofocus]')?.focus();
  }, [step, open]);

  const close = (): void => {
    setChatId('');
    setCode('');
    setStep(1);
    setError(null);
    setInvalid(null);
    onClose();
  };

  async function send(): Promise<void> {
    setInvalid(null);
    const parsed = Number.parseInt(chatId.trim(), 10);
    if (!Number.isFinite(parsed) || chatId.trim().length === 0) {
      setInvalid('A chat id is a number. Ask @userinfobot in Telegram for yours.');
      return;
    }
    setBusy(true);
    setError(null);
    const result = await startTelegramVerification(me.csrf_token, parsed);
    setBusy(false);
    if (!result.ok) {
      setError(result.error);
      return;
    }
    setStep(2);
  }

  async function verify(): Promise<void> {
    setBusy(true);
    setError(null);
    const result = await confirmTelegramVerification(me.csrf_token, code);
    setBusy(false);
    if (!result.ok) {
      setError(result.error);
      return;
    }
    close();
    toast('Telegram chat verified for password recovery.');
    onRefresh();
  }

  return (
    <Dialog
      open={open}
      size="sm"
      title="Telegram recovery chat"
      dismissible={false}
      onClose={close}
    >
      <p className="t-meta m-0 step-indicator">Step {String(step)} of 2</p>
      {step === 1 ? (
        <form
          className="stack"
          onSubmit={(event) => {
            event.preventDefault();
            void send();
          }}
        >
          <Field
            label="Telegram chat id"
            value={chatId}
            onChange={setChatId}
            inputMode="numeric"
            autoFocus
            hint="Message the bot first, then ask @userinfobot for your numeric id."
            error={invalid}
          />
          {error !== null && <ErrorNotice error={error} />}
          <div className="dialog__actions">
            <Button variant="ghost" disabled={busy} onClick={close}>
              Cancel
            </Button>
            <Button variant="primary" type="submit" busy={busy} busyLabel="Sending a code…">
              Send a code
            </Button>
          </div>
        </form>
      ) : (
        <form
          className="stack"
          onSubmit={(event) => {
            event.preventDefault();
            void verify();
          }}
        >
          <p className="t-secondary m-0">
            Enter the six-digit code the bot just sent to that chat.
          </p>
          <Field
            label="Verification code"
            value={code}
            onChange={setCode}
            inputMode="numeric"
            autoComplete="one-time-code"
            mono
            maxLength={10}
            autoFocus
            error={fieldMessage(error, 'code')}
          />
          {error !== null && fieldMessage(error, 'code') === null && <ErrorNotice error={error} />}
          <div className="dialog__actions">
            <Button
              variant="ghost"
              disabled={busy}
              onClick={() => {
                setStep(1);
                setError(null);
              }}
            >
              Use a different chat
            </Button>
            <Button variant="primary" type="submit" busy={busy} busyLabel="Verifying…">
              Verify this chat
            </Button>
          </div>
        </form>
      )}
    </Dialog>
  );
}

// ---------------------------------------------------------------------------
// Email (ADR-0035)
// ---------------------------------------------------------------------------

function EmailRow(): React.JSX.Element {
  const { me } = useSession();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [sent, setSent] = useState(false);

  async function send(): Promise<void> {
    setBusy(true);
    setError(null);
    const result = await startEmailVerification(me.csrf_token);
    setBusy(false);
    if (!result.ok) {
      setError(result.error);
      return;
    }
    setSent(true);
    toast(`Verification link sent to ${me.email}.`);
  }

  const description = !me.email_available
    ? 'This server cannot send email: the owner has not configured an email provider.'
    : me.email_bounced
      ? `Messages to ${me.email} bounced${me.email_bounce_reason === null ? '' : ` (${me.email_bounce_reason})`}. Check the address with the owner.`
      : me.email_verified
        ? `${me.email} is verified and can receive reset links and sign-in alerts.`
        : sent
          ? `A link is on its way to ${me.email}. Open it and press Confirm; it works for 24 hours.`
          : `Confirm that ${me.email} is yours, so reset links and sign-in alerts can go there.`;

  return (
    <SettingRow title="Email address" description={description}>
      <span className="setting-row__actions">
        {me.email_bounced ? (
          <Badge tone="error">Bounced</Badge>
        ) : me.email_verified ? (
          <Badge tone="ok">Verified</Badge>
        ) : (
          <Badge tone="warn">Not verified</Badge>
        )}
        {!me.email_verified && me.email_available && (
          <Button
            variant="secondary"
            busy={busy}
            busyLabel="Sending…"
            onClick={() => {
              void send();
            }}
          >
            {sent ? 'Send again' : 'Send verification link'}
          </Button>
        )}
      </span>
      {error !== null && <ErrorNotice error={error} />}
    </SettingRow>
  );
}

function ChannelRow(): React.JSX.Element {
  const { me, setMe } = useSession();
  const [error, setError] = useState<ApiError | null>(null);
  const telegramReady = me.telegram_available && me.telegram_verified;
  const emailReady = me.email_available && me.email_verified;

  async function choose(value: string): Promise<void> {
    const channel: RecoveryChannel = value === 'email' ? 'email' : 'telegram';
    setError(null);
    const result = await updatePreferences(me.csrf_token, { recovery_channel: channel });
    if (!result.ok) {
      setError(result.error);
      return;
    }
    setMe(result.data);
    toast(
      channel === 'email'
        ? 'Security messages now go by email.'
        : 'Security messages now go to Telegram.',
    );
  }

  return (
    <SettingRow
      title="Channel"
      description="If the chosen channel stops working, messages fall back to the other verified one."
    >
      <SegmentedControl
        label="Send security messages by"
        value={me.recovery_channel}
        onChange={(value) => {
          void choose(value);
        }}
        options={[
          { value: 'telegram', label: 'Telegram', disabled: !telegramReady },
          { value: 'email', label: 'Email', disabled: !emailReady },
        ]}
      />
      {error !== null && <ErrorNotice error={error} />}
    </SettingRow>
  );
}

function SigninAlertsRow(): React.JSX.Element {
  const { me, setMe } = useSession();
  const [error, setError] = useState<ApiError | null>(null);
  const anyReady =
    (me.telegram_available && me.telegram_verified) || (me.email_available && me.email_verified);

  async function toggle(on: boolean): Promise<void> {
    setError(null);
    const result = await updatePreferences(me.csrf_token, { signin_alerts: on });
    if (!result.ok) {
      setError(result.error);
      return;
    }
    setMe(result.data);
    toast(on ? 'Sign-in alerts on.' : 'Sign-in alerts off.');
  }

  return (
    <SettingRow
      title="Sign-in alerts"
      description={
        anyReady
          ? 'A message every time your account is signed in to, with the network and browser.'
          : 'Verify Telegram or your email address first: alerts need somewhere to go.'
      }
    >
      <Switch
        label="Sign-in alerts"
        hideLabel
        checked={me.signin_alerts}
        disabled={!anyReady && !me.signin_alerts}
        onChange={(on) => {
          void toggle(on);
        }}
      />
      {error !== null && <ErrorNotice error={error} />}
    </SettingRow>
  );
}
