/** The world repeats past 180° on both maps, whole rather than in part (ERRORS E113). */

import { describe, expect, it } from 'vitest';
import { homeRing, nearestLng, worldsIn } from './worlds';

describe('worldsIn', () => {
  it('shows a shape once in an ordinary view', () => {
    expect(worldsIn(68, 97, 60, 100, 360)).toEqual([0]);
  });

  it('repeats every shape a wide view reaches, however far it is from 180°', () => {
    // The reported view: centred on the Pacific, about 500° wide. India and Brazil included.
    expect(worldsIn(68, 97, -370, 90, 360)).toEqual([-1, 0]);
    expect(worldsIn(-74, -35, -370, 90, 360)).toEqual([0]);
    expect(worldsIn(68, 97, -600, 500, 360)).toEqual([-1, 0, 1]);
  });

  it('handles a shape stored past 180°, and a view with nothing of it', () => {
    expect(worldsIn(177, 182, -185, -170, 360)).toEqual([-1]);
    expect(worldsIn(10, 20, 100, 120, 360)).toEqual([]);
  });
});

describe('a point or shape on a repeat', () => {
  it('finds the nearest repeat of a meridian', () => {
    expect(nearestLng(77, -170)).toBe(-283);
    expect(nearestLng(77, 80)).toBe(77);
    expect(nearestLng(-283, 0)).toBe(77);
  });

  it('brings a drawn ring back to the longitudes the api accepts, unchanged otherwise', () => {
    expect(
      homeRing([
        [12, -283],
        [13, -282],
        [12, -282],
      ]),
    ).toEqual([
      [12, 77],
      [13, 78],
      [12, 78],
    ]);
    expect(homeRing([[12, 77.123456]])).toEqual([[12, 77.123456]]);
    expect(homeRing([])).toEqual([]);
  });
});
