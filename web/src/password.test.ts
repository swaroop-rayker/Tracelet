/** The strength hint agrees with the server's rules on the cases its tests pin (ADR-0036). */

import { describe, expect, it } from 'vitest';
import { predictableShare, score } from '@/password';

describe('password strength mirror', () => {
  it('scores like the server', () => {
    expect(score('aaaaaaaaaaaa')).toBe(0);
    expect(score('284619375028')).toBe(1);
    expect(score('kxqmbvtrwplz')).toBe(2);
    expect(score('Brisk-Lantern-Harbour-42')).toBe(4);
  });

  it('finds runs of neighbouring keys', () => {
    for (const p of ['234567890123', 'qwertyuiop12', 'zyxwvutsrqpo']) {
      expect(predictableShare(p)).toBeGreaterThanOrEqual(0.6);
    }
    expect(predictableShare('Brisk-Lantern-Harbour-42')).toBeLessThan(0.6);
  });
});
