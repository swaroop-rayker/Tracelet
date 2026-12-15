/**
 * The password strength estimate, mirrored from `api/src/tracelet/auth/passwords.py`
 * (ADR-0036). A hint while typing; the server is the judge and also checks what this cannot
 * (the account and site names, the breach corpus).
 */

const KEYBOARD_ROWS = ['`1234567890-=', 'qwertyuiop[]\\', "asdfghjkl;'", 'zxcvbnm,./'];
const RUN = 4;

function isAlnum(c: string): boolean {
  return /^[a-z0-9]$/i.test(c);
}

function isDigit(c: string): boolean {
  return /^[0-9]$/.test(c);
}

/** One step along the alphabet, the digits or a keyboard row, either direction. */
export function adjacent(a: string, b: string): boolean {
  const x = a.toLowerCase();
  const y = b.toLowerCase();
  if (
    isAlnum(x) &&
    isAlnum(y) &&
    Math.abs(x.charCodeAt(0) - y.charCodeAt(0)) === 1 &&
    isDigit(x) === isDigit(y)
  ) {
    return true;
  }
  return KEYBOARD_ROWS.some((row) => {
    const i = row.indexOf(x);
    const j = row.indexOf(y);
    return i >= 0 && j >= 0 && Math.abs(i - j) === 1;
  });
}

/** The share of characters inside a run of 4+ neighbouring or repeated characters. */
export function predictableShare(password: string): number {
  const chars = Array.from(password);
  if (chars.length === 0) return 0;
  const covered: boolean[] = chars.map(() => false);
  let start = 0;
  for (let i = 1; i <= chars.length; i++) {
    const prev = chars[i - 1] ?? '';
    const cur = chars[i] ?? '';
    const continuing = i < chars.length && (adjacent(prev, cur) || prev === cur);
    if (!continuing) {
      if (i - start >= RUN) for (let k = start; k < i; k++) covered[k] = true;
      start = i;
    }
  }
  return covered.filter(Boolean).length / chars.length;
}

export function estimateBits(password: string): number {
  const chars = Array.from(password);
  let pool = 0;
  if (chars.some((c) => /[a-z]/.test(c))) pool += 26;
  if (chars.some((c) => /[A-Z]/.test(c))) pool += 26;
  if (chars.some((c) => isDigit(c))) pool += 10;
  if (chars.some((c) => /^[\x20-\x7e]$/.test(c) && !isAlnum(c))) pool += 33;
  if (chars.some((c) => c.charCodeAt(0) > 0x7f)) pool += 100;
  if (pool === 0) return 0;
  let effective = 0;
  chars.forEach((c, i) => {
    const prev = i > 0 ? (chars[i - 1] ?? '') : '';
    if (i > 0 && c === prev) effective += 0.25;
    else if (i > 0 && adjacent(prev, c)) effective += 0.5;
    else effective += 1;
  });
  return effective * Math.log2(pool);
}

/** 0 (very weak) .. 4 (strong), the server's scale; below 2 is refused. */
export function score(password: string): number {
  const bits = estimateBits(password);
  for (const [threshold, value] of [
    [28, 0],
    [40, 1],
    [60, 2],
    [80, 3],
  ] as const) {
    if (bits < threshold) return value;
  }
  return 4;
}

export const STRENGTH_WORDS = ['Very weak', 'Weak', 'Fair', 'Good', 'Strong'] as const;
