/**
 * The admin authentication endpoints (docs/API.md §4, §5).
 *
 * One function per endpoint, each returning a parsed result. Shapes are narrowed by
 * hand until `zod` and the generated client arrive in M5; the generated types in
 * `src/api/generated/schema.d.ts` are the contract, and these parsers are what
 * enforces it at runtime.
 *
 * Note what is deliberately absent: nothing here stores the session. The session is
 * an opaque `__Host-` cookie the browser holds and this code cannot read, which is
 * the point -- there is no token in `localStorage` for a script injection to steal.
 * The only thing kept in memory is the CSRF token.
 */

import { noContent, request, type ApiResult } from '@/api/client';

const AUTH = '/api/v1/auth';
const ADMINS = '/api/v1/admins';

export type AdminRole = 'owner' | 'analyst';
export type AdminStatus = 'pending_enrollment' | 'active' | 'disabled';

export interface Me {
  readonly id: string;
  readonly email: string;
  readonly display_name: string;
  readonly role: AdminRole;
  readonly status: AdminStatus;
  readonly timezone: string;
  readonly theme: string;
  /** How often System Health polls for this admin (F10.AC1): 5, 15, 30 or 60. */
  readonly health_refresh_seconds: number;
  readonly totp_enrolled: boolean;
  readonly telegram_verified: boolean;
  readonly recovery_codes_remaining: number;
  readonly csrf_token: string;
  readonly session_id: string;
  readonly session_expires_at: string;
  /** The zone analytics buckets are cut in (ADR-0016). */
  readonly reporting_tz: string;
  /** ADR-0035: the address, verified only by a link sent to it; a bounce unverifies it. */
  readonly email_verified: boolean;
  readonly email_bounced: boolean;
  readonly email_bounce_reason: string | null;
  /** Where reset links and sign-in alerts go. */
  readonly recovery_channel: RecoveryChannel;
  readonly signin_alerts: boolean;
  /** Whether this server can send by email, or by Telegram, at all. */
  readonly email_available: boolean;
  readonly telegram_available: boolean;
  /** ADR-0033: where share links live (the link host behind Cloudflare). */
  readonly link_base_url: string;
}

export type RecoveryChannel = 'telegram' | 'email';

export interface MfaChallenge {
  readonly mfa_token: string;
  readonly expires_at: string;
}

export interface Enrollment {
  readonly secret: string;
  readonly otpauth_uri: string;
  readonly recovery_codes: readonly string[];
  readonly hint: string;
  readonly confirm_token: string;
}

export interface SessionSummary {
  readonly id: string;
  readonly created_at: string;
  readonly last_seen_at: string;
  readonly expires_at: string;
  readonly ip_prefix: string | null;
  readonly current: boolean;
}

export interface AdminSummary {
  readonly id: string;
  readonly email: string;
  readonly display_name: string;
  readonly role: AdminRole;
  readonly status: AdminStatus;
  readonly totp_enrolled: boolean;
  readonly telegram_verified: boolean;
  readonly email_verified: boolean;
  readonly email_bounced: boolean;
  readonly email_bounce_reason: string | null;
  readonly recovery_channel: RecoveryChannel;
  readonly last_login_at: string | null;
  readonly locked_until: string | null;
  readonly created_at: string;
}

// ---------------------------------------------------------------------------
// Narrowing
// ---------------------------------------------------------------------------

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function str(value: unknown): value is string {
  return typeof value === 'string';
}

function parseMe(value: unknown): Me | null {
  if (!isRecord(value)) return null;
  const {
    id,
    email,
    display_name,
    role,
    status,
    timezone,
    theme,
    health_refresh_seconds,
    totp_enrolled,
    telegram_verified,
    recovery_codes_remaining,
    csrf_token,
    session_id,
    session_expires_at,
    reporting_tz,
    email_verified,
    email_bounced,
    email_bounce_reason,
    recovery_channel,
    signin_alerts,
    email_available,
    telegram_available,
    link_base_url,
  } = value;
  if (!str(id) || !str(email) || !str(display_name) || !str(timezone) || !str(theme)) return null;
  if (role !== 'owner' && role !== 'analyst') return null;
  if (status !== 'pending_enrollment' && status !== 'active' && status !== 'disabled') return null;
  if (typeof totp_enrolled !== 'boolean' || typeof telegram_verified !== 'boolean') return null;
  if (typeof recovery_codes_remaining !== 'number') return null;
  if (typeof health_refresh_seconds !== 'number') return null;
  if (!str(csrf_token) || !str(session_id) || !str(session_expires_at)) return null;
  if (!str(reporting_tz)) return null;
  if (typeof email_verified !== 'boolean' || typeof email_bounced !== 'boolean') return null;
  if (typeof signin_alerts !== 'boolean') return null;
  if (typeof email_available !== 'boolean' || typeof telegram_available !== 'boolean') return null;
  if (recovery_channel !== 'telegram' && recovery_channel !== 'email') return null;
  if (!str(link_base_url)) return null;
  return {
    id,
    email,
    display_name,
    role,
    status,
    timezone,
    theme,
    health_refresh_seconds,
    totp_enrolled,
    telegram_verified,
    recovery_codes_remaining,
    csrf_token,
    session_id,
    session_expires_at,
    reporting_tz,
    email_verified,
    email_bounced,
    email_bounce_reason: str(email_bounce_reason) ? email_bounce_reason : null,
    recovery_channel,
    signin_alerts,
    email_available,
    telegram_available,
    link_base_url,
  };
}

function parseMfaChallenge(value: unknown): MfaChallenge | null {
  if (!isRecord(value)) return null;
  const { mfa_token, expires_at } = value;
  return str(mfa_token) && str(expires_at) ? { mfa_token, expires_at } : null;
}

function parseEnrollment(value: unknown): Enrollment | null {
  if (!isRecord(value)) return null;
  const { secret, otpauth_uri, recovery_codes, hint, confirm_token } = value;
  if (!str(secret) || !str(otpauth_uri) || !str(hint) || !str(confirm_token)) return null;
  if (!Array.isArray(recovery_codes) || !recovery_codes.every(str)) return null;
  return { secret, otpauth_uri, recovery_codes, hint, confirm_token };
}

function parseSessions(value: unknown): readonly SessionSummary[] | null {
  if (!Array.isArray(value)) return null;
  const rows: SessionSummary[] = [];
  for (const entry of value) {
    if (!isRecord(entry)) return null;
    const { id, created_at, last_seen_at, expires_at, ip_prefix, current } = entry;
    if (!str(id) || !str(created_at) || !str(last_seen_at) || !str(expires_at)) return null;
    if (typeof current !== 'boolean') return null;
    rows.push({
      id,
      created_at,
      last_seen_at,
      expires_at,
      ip_prefix: str(ip_prefix) ? ip_prefix : null,
      current,
    });
  }
  return rows;
}

function parseAdmin(entry: unknown): AdminSummary | null {
  if (!isRecord(entry)) return null;
  const { id, email, display_name, role, status } = entry;
  if (!str(id) || !str(email) || !str(display_name)) return null;
  if (role !== 'owner' && role !== 'analyst') return null;
  if (status !== 'pending_enrollment' && status !== 'active' && status !== 'disabled') {
    return null;
  }
  return {
    id,
    email,
    display_name,
    role,
    status,
    totp_enrolled: entry.totp_enrolled === true,
    telegram_verified: entry.telegram_verified === true,
    email_verified: entry.email_verified === true,
    email_bounced: entry.email_bounced === true,
    email_bounce_reason: str(entry.email_bounce_reason) ? entry.email_bounce_reason : null,
    recovery_channel: entry.recovery_channel === 'email' ? 'email' : 'telegram',
    last_login_at: str(entry.last_login_at) ? entry.last_login_at : null,
    locked_until: str(entry.locked_until) ? entry.locked_until : null,
    created_at: str(entry.created_at) ? entry.created_at : '',
  };
}

function parseAdmins(value: unknown): readonly AdminSummary[] | null {
  if (!Array.isArray(value)) return null;
  const rows: AdminSummary[] = [];
  for (const entry of value) {
    const admin = parseAdmin(entry);
    if (admin === null) return null;
    rows.push(admin);
  }
  return rows;
}

/**
 * A one-time setup link: shown once, never stored by the client (API §5). With
 * `email_sent`, it also went to the invitee by email (ADR-0035); `email_error` says why not.
 */
export interface SetupLink {
  readonly url: string;
  readonly expires_at: string;
  readonly email_sent: boolean;
  readonly email_error: string | null;
}

export interface Invited {
  readonly admin: AdminSummary;
  readonly link: SetupLink;
  /** "verified", "unverified" (DNS could not say) or "skipped" (checks off, a test domain). */
  readonly email_domain: string;
}

function parseInvited(value: unknown): Invited | null {
  if (!isRecord(value)) return null;
  const admin = parseAdmin(value.admin);
  const { enrollment_url, enrollment_expires_at, email_sent, email_error, email_domain } = value;
  if (admin === null || !str(enrollment_url) || !str(enrollment_expires_at)) return null;
  return {
    admin,
    link: {
      url: enrollment_url,
      expires_at: enrollment_expires_at,
      email_sent: email_sent === true,
      email_error: str(email_error) ? email_error : null,
    },
    email_domain: str(email_domain) ? email_domain : 'skipped',
  };
}

function parseSetupLink(value: unknown): SetupLink | null {
  if (!isRecord(value)) return null;
  const { url, expires_at, email_sent, email_error } = value;
  return str(url) && str(expires_at)
    ? {
        url,
        expires_at,
        email_sent: email_sent === true,
        email_error: str(email_error) ? email_error : null,
      }
    : null;
}

function parseCodes(value: unknown): readonly string[] | null {
  return Array.isArray(value) && value.every(str) ? value : null;
}

// ---------------------------------------------------------------------------
// Sign in
// ---------------------------------------------------------------------------

/** Step 1 of 2. Returns a short-lived MFA token -- deliberately not a session. */
export function login(email: string, password: string): Promise<ApiResult<MfaChallenge>> {
  return request(`${AUTH}/login`, {
    method: 'POST',
    body: { email, password },
    parse: parseMfaChallenge,
  });
}

/** Step 2 of 2. The session cookie and the CSRF token arrive with the response. */
export function submitMfa(mfaToken: string, code: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/mfa`, {
    method: 'POST',
    body: { mfa_token: mfaToken, code },
    parse: noContent,
  });
}

/**
 * Bypasses both factors, which is what a recovery code is for. Single-use.
 *
 * Not named after the endpoint (`useRecoveryCode`) because `use` is the React hook
 * prefix, and eslint's rules-of-hooks is right to reject it: a function that looks
 * like a hook and is called conditionally inside a handler is a real bug pattern.
 */
export function signInWithRecoveryCode(email: string, code: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/recovery-code`, {
    method: 'POST',
    body: { email, code },
    parse: noContent,
  });
}

export function fetchMe(): Promise<ApiResult<Me>> {
  return request(`${AUTH}/me`, { parse: parseMe });
}

export function logout(csrfToken: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/logout`, { method: 'POST', csrfToken, parse: noContent });
}

// ---------------------------------------------------------------------------
// Enrolment
// ---------------------------------------------------------------------------

/**
 * Sets the first password and returns the TOTP secret plus ten recovery codes.
 *
 * Returned exactly once. Neither is retrievable afterwards, which is why the page
 * that calls this must not navigate away before the admin has saved them.
 */
export function enroll(
  token: string,
  password: string,
  emailToken: string | null = null,
): Promise<ApiResult<Enrollment>> {
  return request(`${AUTH}/enroll`, {
    method: 'POST',
    // ADR-0035: present when the invitation arrived by email; finishing proves the address.
    body: emailToken === null ? { token, password } : { token, password, email_token: emailToken },
    parse: parseEnrollment,
  });
}

/** Proves the authenticator works, activates the account and signs in. */
export function confirmTotp(confirmToken: string, code: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/totp/confirm`, {
    method: 'POST',
    body: { confirm_token: confirmToken, code },
    parse: noContent,
  });
}

/**
 * New recovery codes, which needs both factors again (ERRORS E100): each code signs in
 * without either, so a session alone must not mint them. A wrong pair is 403 STEP_UP_FAILED.
 */
export function regenerateRecoveryCodes(
  csrfToken: string,
  currentPassword: string,
  code: string,
): Promise<ApiResult<readonly string[]>> {
  return request(`${AUTH}/totp/regenerate-codes`, {
    method: 'POST',
    csrfToken,
    body: { current_password: currentPassword, code },
    parse: parseCodes,
  });
}

// ---------------------------------------------------------------------------
// Password
// ---------------------------------------------------------------------------

export function changePassword(
  csrfToken: string,
  currentPassword: string,
  newPassword: string,
): Promise<ApiResult<null>> {
  return request(`${AUTH}/password`, {
    method: 'POST',
    csrfToken,
    body: { current_password: currentPassword, new_password: newPassword },
    parse: noContent,
  });
}

/** Always answers 202, whether or not the account exists (F8.AC10). */
export function requestPasswordReset(email: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/reset/request`, {
    method: 'POST',
    body: { email },
    parse: noContent,
  });
}

export function confirmPasswordReset(token: string, newPassword: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/reset/confirm`, {
    method: 'POST',
    body: { token, new_password: newPassword },
    parse: noContent,
  });
}

// ---------------------------------------------------------------------------
// Sessions and admins
// ---------------------------------------------------------------------------

export function fetchSessions(): Promise<ApiResult<readonly SessionSummary[]>> {
  return request(`${AUTH}/sessions`, { parse: parseSessions });
}

export function revokeSession(csrfToken: string, sessionId: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
    csrfToken,
    parse: noContent,
  });
}

export function fetchAdmins(): Promise<ApiResult<readonly AdminSummary[]>> {
  return request(ADMINS, { parse: parseAdmins });
}

// Owner only, every call audited server-side (API §5, CLAUDE.md invariant 9). The client adds
// no rule of its own: the last-owner and self-delete refusals come back as errors to show.

export function createAdmin(
  csrfToken: string,
  invite: {
    readonly email: string;
    readonly display_name: string;
    readonly role: AdminRole;
    /** ADR-0035: also email the invitation. */
    readonly send_email?: boolean;
    /** Accept an address the typo check questioned. */
    readonly confirm_domain?: boolean;
  },
): Promise<ApiResult<Invited>> {
  return request(ADMINS, { method: 'POST', csrfToken, body: invite, parse: parseInvited });
}

export function updateAdmin(
  csrfToken: string,
  adminId: string,
  change: {
    readonly display_name?: string;
    readonly role?: AdminRole;
    readonly status?: AdminStatus;
  },
): Promise<ApiResult<AdminSummary>> {
  return request(`${ADMINS}/${encodeURIComponent(adminId)}`, {
    method: 'PATCH',
    csrfToken,
    body: change,
    parse: parseAdmin,
  });
}

export function deleteAdmin(csrfToken: string, adminId: string): Promise<ApiResult<null>> {
  return request(`${ADMINS}/${encodeURIComponent(adminId)}`, {
    method: 'DELETE',
    csrfToken,
    parse: noContent,
  });
}

export function issueSetupLink(
  csrfToken: string,
  adminId: string,
  sendEmail = false,
): Promise<ApiResult<SetupLink>> {
  return request(`${ADMINS}/${encodeURIComponent(adminId)}/enrollment-token`, {
    method: 'POST',
    csrfToken,
    body: { send_email: sendEmail },
    parse: parseSetupLink,
  });
}

// ---------------------------------------------------------------------------
// Telegram recovery channel
// ---------------------------------------------------------------------------

export function startTelegramVerification(
  csrfToken: string,
  chatId: number,
): Promise<ApiResult<null>> {
  return request(`${AUTH}/telegram/verify/start`, {
    method: 'POST',
    csrfToken,
    body: { chat_id: chatId },
    parse: noContent,
  });
}

export function confirmTelegramVerification(
  csrfToken: string,
  code: string,
): Promise<ApiResult<null>> {
  return request(`${AUTH}/telegram/verify/confirm`, {
    method: 'POST',
    csrfToken,
    body: { code },
    parse: noContent,
  });
}

// ---------------------------------------------------------------------------
// Email channel (ADR-0035)
// ---------------------------------------------------------------------------

/** Email yourself a single-use link that confirms your address. */
export function startEmailVerification(csrfToken: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/email/verify/start`, { method: 'POST', csrfToken, parse: noContent });
}

/** No session needed: the token is the proof. */
export function confirmEmailVerification(token: string): Promise<ApiResult<null>> {
  return request(`${AUTH}/email/verify/confirm`, {
    method: 'POST',
    body: { token },
    parse: noContent,
  });
}

/**
 * Persist a preference (F9.AC16, F10.AC1), or where security messages go (ADR-0035:
 * `recovery_channel`, `signin_alerts` -- verified channels only, audited). Returns `/me`.
 */
export function updatePreferences(
  csrfToken: string,
  preferences: {
    readonly theme?: string;
    readonly timezone?: string;
    readonly health_refresh_seconds?: number;
    readonly recovery_channel?: RecoveryChannel;
    readonly signin_alerts?: boolean;
  },
): Promise<ApiResult<Me>> {
  return request(`${AUTH}/me/preferences`, {
    method: 'PATCH',
    body: preferences,
    csrfToken,
    parse: parseMe,
  });
}
