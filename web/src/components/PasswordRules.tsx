/**
 * The live password checklist (DESIGN §10.8, §10.9, §12 E28), shared by Settings › Security,
 * enrolment and the password reset. It shows only what can be seen while typing; the server
 * (`auth/service.py validate_password`, ADR-0036) is the judge, and checks the rest when you
 * save -- the account and site names, common words, and the breach corpus.
 */

import { Checklist } from '@/components/ui';
import { predictableShare, score, STRENGTH_WORDS } from '@/password';

/** The server's MIN_PASSWORD_LENGTH; a hint here, enforced there. */
const MIN_PASSWORD = 12;
/** The server's MIN_SCORE. */
const MIN_SCORE = 2;

export function PasswordRules({
  password,
  repeat,
}: {
  readonly password: string;
  readonly repeat: string;
}): React.JSX.Element {
  const strength = score(password);
  return (
    <div className="stack-sm">
      <Checklist
        label="Password rules"
        items={[
          {
            key: 'length',
            text: `At least ${String(MIN_PASSWORD)} characters`,
            met: password.length >= MIN_PASSWORD,
          },
          {
            key: 'runs',
            text: 'Not mostly a run of neighbouring keys (like 2345 or qwerty)',
            met: password !== '' && predictableShare(password) < 0.6,
          },
          {
            key: 'strength',
            text: `Strength: ${password === '' ? '—' : (STRENGTH_WORDS[strength] ?? '—')} (Fair or better)`,
            met: password !== '' && strength >= MIN_SCORE,
          },
          { key: 'repeat', text: 'Repeated exactly', met: password !== '' && password === repeat },
        ]}
      />
      <p className="t-meta m-0">
        It must also not contain your account name or the site name, be built around a common word,
        or appear in a known data breach. That is checked when you save.
      </p>
    </div>
  );
}
