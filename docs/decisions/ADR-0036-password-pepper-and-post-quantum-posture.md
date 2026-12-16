# ADR-0036 — Peppered password hashes, a stronger password check, and the post-quantum posture

**Status:** Accepted (2026-12-15). Requested by the repository owner ("encryption/decryption,
or stronger hashing, of passwords, basic password-strength checking, and the feasibility of
post-quantum cryptography for this project").
**Deciders:** repository owner
**Amends:** SPEC F8.AC1, F8.AC17 (SPEC §11 row 44); `crypto/hashing.py`
**Relates to:** ADR-0007 (AES-256-GCM at rest), ADR-0008 (sessions), ADR-0014 (backups),
ADR-0033 (TLS at the origin), CLAUDE.md §5 (Argon2id pinned at 32 MiB)

---

## Context

**Passwords.** They are Argon2id at `m=32 MiB, t=3, p=1` (F8.AC1), which is the right
primitive: a password must never be *decryptable*, because a reversible password is a stolen
password the moment the key is. The weakness is elsewhere. Backups are `pg_dump` files the
owner downloads to a PC every week (F12.AC11), and they contain every hash. Whoever obtains
one file can start guessing offline; the 32 MiB cost is what the 1 GB box can afford, not
what an attacker's GPUs mind.

The policy (F8.AC17) checks length, a 14-word list, the account and site names and
repetition. `234567890123` and `Password2024!` both pass.

**Post-quantum.** The owner asked what a cryptographically relevant quantum computer would
break here and what can be done now. Inventory, measured on 2026-12-15:

| Where | Primitive | Quantum impact |
|---|---|---|
| Browser -> Cloudflare | TLS 1.3, hybrid X25519MLKEM768 by default at Cloudflare and in current Chrome, Firefox, Edge and Safari | Already PQ for key exchange |
| Cloudflare -> origin, and browser -> origin on the DuckDNS host | Caddy v2.11.7 (Go >= 1.24): X25519MLKEM768 offered and preferred by default | PQ wherever the peer offers it |
| API -> Telegram, Brevo, ipwho.is, Nominatim, HIBP | Python 3.13 on Debian 13, OpenSSL 3.5.7: ML-KEM hybrid groups in the default list | PQ wherever the server offers it |
| Certificates (Let's Encrypt, Cloudflare Origin CA) | ECDSA / RSA signatures | Breakable by a future quantum computer, but only for connections made **after** one exists: nothing recorded today can be forged later |
| Sessions, reset, enrolment and verification tokens | 256-bit random, stored as SHA-256 | Grover halves to 128-bit: safe |
| IP and TOTP secrets at rest | AES-256-GCM | 128-bit post-quantum: safe |
| Visitor identity, enrichment nonce, CSRF | HMAC-SHA256 | Safe |
| Passwords, recovery codes | Argon2id | Safe (Grover offers at most a square root on a memory-hard search) |
| TOTP | HMAC-SHA1 (RFC 6238) | Safe: no structure for a quantum algorithm to use |
| SSH to the VM | OpenSSH 9.2: `sntrup761x25519` hybrid by default | Already PQ |

Nothing in the application uses RSA, ECDH or ECDSA of its own: there are no JWTs, no signed
cookies and no asymmetric keys (ADR-0008 chose opaque tokens). The only exposure to "harvest
now, decrypt later" is TLS key exchange, and every hop already offers a hybrid ML-KEM group.

## Decision

1. **Pepper every password hash.** With `TRACELET_PASSWORD_PEPPER` set (32 bytes, hex, a file
   or an environment variable kept like `ip_key`, **never in the database or a backup**), a
   password is hashed as `Argon2id(HMAC-SHA256(pepper, "tracelet.password.v1" || password))`.
   `password_params` records the pepper's identifier (the first 8 hex characters of its
   SHA-256, never the pepper). Verification picks the configured pepper by that identifier;
   `TRACELET_PASSWORD_PEPPER_PREVIOUS` is accepted for a rotation. **Existing hashes are
   upgraded at the next successful sign-in**, the same mechanism that already rehashes on a
   parameter change. Argon2 parameters are unchanged (CLAUDE.md §5). A stolen backup alone
   can no longer be attacked offline. Production warns at boot while the pepper is unset;
   it does not refuse to start, so a deploy before the secret is added still serves.
2. **A stronger password check** (F8.AC17 extended), the same rules in the API and as a live
   meter in the three password forms:
   - runs of sequential or keyboard-adjacent characters (`234567`, `qwerty`, `zyxw`) may not
     make up most of the password -- `TOO_PREDICTABLE`;
   - a common base word dressed with digits and symbols (`Password2024!`, `Welcome@123`)
     is `TOO_COMMON`, from a short curated list of the words people reach for;
   - an estimated strength score (0-4) from length, character variety, repetition and runs;
     below 2 is `TOO_WEAK`;
   - **a breached-password check** against Have I Been Pwned's range API by k-anonymity:
     only the first 5 hexadecimal characters of the password's SHA-1 leave the server, with
     padding requested; a match is `BREACHED`. 2 s budget; if the service cannot answer, the
     check is skipped and logged, never blocking (`TRACELET_BREACHED_PASSWORD_CHECK`, on by
     default in production, off in development and tests).
3. **Post-quantum: keep the hybrid key exchange that is already negotiated, and prove it.**
   No application cryptography changes: everything it does is symmetric or hash-based at
   >= 128-bit post-quantum strength. The release checklist gains a check that the origin
   negotiates `X25519MLKEM768` (an OpenSSL 3.5 client: `openssl s_client -groups
   X25519MLKEM768`). Caddy's curve list is **not** pinned: Go's default already prefers the
   hybrid and will follow the standards; a pinned list would only freeze today's.
4. **Not now, with the trigger to revisit:** post-quantum certificates (ML-DSA) -- no public
   CA or Cloudflare's Origin CA issues them yet, and the risk they address is only real after
   a quantum computer exists. Revisit when either CA offers ML-DSA or hybrid certificates.

## Alternatives considered

| Option | Why rejected |
|---|---|
| Encrypt passwords (reversible) | A password that can be decrypted is a password one key away from disclosure; hashing is the standard for a reason |
| Raise Argon2 memory | One sign-in at 64 MiB+ risks the 1 GB box (CLAUDE.md §5); the pepper buys more against a stolen backup than doubling the memory would |
| Store the pepper in the database | A backup would carry it, which defeats its purpose |
| Derive the pepper from `TRACELET_PEPPER_STABLE` | Rotating visitor identity would lock every admin out |
| `zxcvbn` | ~1 MB of dictionaries in every worker and a second copy in the bundle, for two admins; the curated rules plus the breach check catch what matters here |
| Hash the whole password to HIBP, or download the breach corpus | The first discloses the password's hash; the second is ~30 GB |
| Enable ML-KEM via a custom TLS build or pinned curves | Already the default in both Go and OpenSSL 3.5; pinning would freeze the list |
| PQ signatures for tokens | The tokens are not signed; they are random and stored hashed |

## Consequences

**Positive:** a leaked backup is useless for guessing passwords; the obvious weak passwords
that passed are refused, with a reason; the PQ status of every hop is written down and
checked at release instead of assumed.

**Negative, accepted:**
- One more secret to keep beside `ip_key`; losing it means every admin resets through the
  break-glass CLI (F8.AC8) -- written into the runbook.
- A breach check sends a 5-character hash prefix to a third party when a password is set,
  and nothing when the service is down.
- Until the pepper is set, nothing changes for existing hashes.
