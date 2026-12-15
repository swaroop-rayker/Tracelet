# ADR-0035 — Email as a second account channel (Brevo), verified addresses, and the admin's choice of channel

**Status:** Accepted (2026-12-15). Requested by the repository owner ("production-grade email
verification for registration, sign-in and password reset, using a free service like Brevo
... do NOT scrap Telegram for auth, let the owner choose Telegram or email").
**Deciders:** repository owner
**Amends:** ADR-0008 (Telegram as the recovery channel), SPEC C6, F8.AC7, F8.AC10, F8.AC15
(SPEC §11 row 43); ARCHITECTURE §8 (`email-validator` and `dnspython`, rejected in M1 because
nothing sent email -- ERRORS E9)
**Relates to:** ADR-0009 (outbox; reset links are sent synchronously), ADR-0010 (rate limits),
ADR-0033 (`TRACELET_DASHBOARD_HOST`), F8.AC9, F8.AC17, RISKS R18

---

## Context

Gate 1 declined an email provider, so Telegram carries both alerts and password recovery,
and an admin's address is only a login identifier (ADR-0008, ERRORS E9). The owner now wants
email as a first-class channel -- verified addresses, invitations and resets by email --
while keeping Telegram, and wants each delivery to go where the account holder chooses.

Two things the request asks for are worth stating precisely, because they decide the design:

- **"Detect emails that are syntactically correct but don't exist."** Only the mailbox's own
  server knows, and asking it directly (an SMTP `RCPT TO` probe) is both unreliable -- catch-all
  domains accept everything, greylisting refuses everything once -- and impossible here: GCP
  blocks outbound port 25. What can be known: whether the address is well formed, whether its
  domain exists and accepts mail (MX, or A/AAAA as the implicit MX, and no RFC 7505 null MX),
  whether it is a throwaway provider or a likely typo, and -- after a message is sent --
  whether the provider reports it **delivered, bounced, blocked or invalid**. And, finally,
  whether its owner clicks the link: the only proof that settles it.
- **"Account registration."** Tracelet has no public sign-up and must not get one: every
  account can read visitor telemetry, and an owner can decrypt addresses. "Registration" is
  the owner's invitation (F8.AC15), now optionally delivered by email.

There is also a defect in the existing channel, found while designing this one (ERRORS E93):
`POST /auth/reset/request` sent the Telegram message **before** answering, only for an account
that exists with a verified chat. The body was identical, but the response time revealed
existence -- the oracle F8.AC10 forbids.

## Decision

1. **Brevo's transactional API** (`POST https://api.brevo.com/v3/smtp/email`, header
   `api-key`), through the existing `httpx`; free tier 300 messages a day. Configured by
   `TRACELET_EMAIL_PROVIDER=brevo`, `TRACELET_BREVO_API_KEY`, `TRACELET_EMAIL_FROM` (a sender
   Brevo has verified, ideally on `soliton.in` with SPF, DKIM and DMARC) and
   `TRACELET_EMAIL_FROM_NAME`. Unset, email is simply unavailable and every screen says so.
   Development may use `TRACELET_EMAIL_PROVIDER=file`, which writes each message to
   `TRACELET_DEV_MAIL_DIR` and is refused in production. Messages are plain: no images, no
   tracking. The runbook has Brevo's own open and click tracking switched off -- click tracking
   would route every token through Brevo's redirector and let mail scanners prefetch it.
2. **Every address an owner enters is checked** before an account is created
   (`auth/emailcheck.py`), each failure a field error with a code:
   - syntax and normalisation by `email-validator` (RFC 5321/5322, IDNA 2008, length limits;
     no quoted local parts, no IP-literal domains; special-use domains such as `.test` and
     `.invalid` refused in production) -- `INVALID_EMAIL`;
   - a curated list of disposable-mailbox domains -- `DISPOSABLE_DOMAIN`;
   - a near-miss of a common mail domain (`gmial.com`) -- `LIKELY_TYPO`, with the suggestion,
     which the owner may override (`confirm_domain`);
   - DNS through `dnspython`'s asynchronous resolver, 3 s budget: the domain -- **any depth of
     subdomain** -- must exist (`DOMAIN_NOT_FOUND`), must not publish a null MX
     (`DOMAIN_REFUSES_MAIL`), and must have an MX or an address record
     (`NO_MAIL_SERVER`). A resolver that cannot answer does not block the invitation; the
     result says the domain is unverified.
   Sign-in, reset and recovery inputs are only checked for shape: a lookup there would cost
   time per attempt and decide nothing an account lookup does not.
3. **Verified means clicked.** `admins.email_verified_at` is set only by a single-use,
   24-hour link (an `email_verify` challenge, hashed, one outstanding per admin) whose
   address is still the account's. Opening the page does not verify it; pressing *Confirm*
   does -- a mail scanner that prefetches links verifies nothing. An invitation sent by email
   carries such a token alongside the enrolment token, so finishing enrolment from the email
   verifies the address; a setup link copied by the owner does not.
4. **Delivery outcomes are watched.** Every message is recorded in `email_messages` (purpose,
   recipient, Brevo's message id, status). A scheduler job asks Brevo for the events of
   messages younger than 48 hours that are not yet final; a hard bounce, `invalid` or `blocked`
   marks the address `email_bounced_at` with the reason and clears `email_verified_at`. Rows
   older than 30 days are deleted.
5. **The account holder chooses the channel**: `admins.recovery_channel` is `telegram`
   (the default, so nothing changes for existing accounts) or `email`, selectable only when
   that channel is verified. A reset link goes to the chosen channel when it is verified, else
   to the other when that one is, else nowhere -- the endpoint still answers `202`. Each admin
   may also turn on **sign-in alerts**, sent on the same channel after every successful
   sign-in (password and TOTP, or a recovery code): the time, the network block, the browser,
   and what to do if it was not them.
6. **Nothing that depends on an account's existence happens before the answer.** Reset
   requests and sign-in alerts are delivered after the response is sent, from their own
   database session, and the outcome is audited there. This fixes E93 for Telegram as well.
7. **Telegram stays.** Visit alerts, digests and every existing Telegram path are unchanged;
   chat verification works as before.

## Alternatives considered

| Option | Why rejected |
|---|---|
| SMTP probing (`RCPT TO`) to detect a missing mailbox | Port 25 is blocked on GCP; catch-alls and greylisting make the answer meaningless; probing a mail server from a VM gets its address listed |
| A third-party verification API (ZeroBounce, Kickbox, ...) | A paid or metered dependency and a second processor of admin addresses, for a handful of invitations |
| Brevo's SMTP relay instead of its API | Needs a long-lived SMTP connection and `smtplib` on the event loop; the API is one HTTPS call with the timeout and breaker the app already uses |
| A Brevo webhook for bounces | An inbound unauthenticated-by-default endpoint on a public host; polling Brevo's events API for a few recent messages needs nothing inbound |
| Public self-registration with email verification | Every account reads visitor telemetry; invitation by an owner stays the only way in (F8.AC15) |
| Email one-time codes as a second factor | Weaker than the mandatory TOTP, and a mailbox is easier to take over than an authenticator |
| Write the RFC 5322 parser ourselves | Internationalised domains and the length rules are easy to get subtly wrong; `email-validator` is small, pure Python and well maintained |
| Replace Telegram with email | The owner asked to keep both and choose |

## Consequences

**Positive:** invitations, verification and resets by email; typos, dead domains and
throwaway addresses refused before an account exists; bounces visible on the Team and
Security pages; the reset timing oracle closed for both channels; sign-in alerts on request.

**Negative, accepted:**
- Two Python dependencies (`email-validator`, `dnspython`; about 6 MB RSS, measured in
  ARCHITECTURE §8) on the admin path only -- the capture path never imports them.
- Brevo becomes a processor of admin email addresses (never of visitor data); the privacy
  page is unaffected because it describes visitors.
- A Brevo API key on the VM: in `.env`, `0600`, in the password manager, never logged.
- 300 messages a day; a burst of resets is rate limited long before that (F8.AC9).
- "Exists" is still only as good as the receiving server's honesty: a catch-all domain
  accepts mail for any name and reports nothing. The verification click remains the proof.
