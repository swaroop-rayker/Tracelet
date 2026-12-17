/**
 * Layout rules that a static render cannot see (no DOM here, ES5), asserted on the stylesheets
 * and the sources.
 */

import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sheet = (name: string): string => readFileSync(new URL(name, import.meta.url), 'utf8');
const data = sheet('./data.css');
const primitives = sheet('./primitives.css');
const tokens = sheet('../index.css');

function rule(css: string, selector: string): string {
  const match = new RegExp(`(^|\\n)${selector.replace(/\./g, '\\.')}\\s*\\{([^}]*)\\}`).exec(css);
  if (match?.[2] === undefined) throw new Error(`no ${selector} rule`);
  return match[2];
}

describe('side-by-side lists (E110)', () => {
  it('a subsection keeps its content at the top instead of stretching it', () => {
    // In a grid-2 the shorter list's cell is as tall as its neighbour; stretched, that slack
    // went into a one-row table's row, which became hundreds of pixels tall.
    const subsection = rule(data, '.subsection');
    expect(subsection).toMatch(/display:\s*grid/);
    expect(subsection).toMatch(/align-content:\s*start/);
  });
});

describe('long tables scroll inside their card (E111)', () => {
  it('the table box is capped and scrolls on both axes', () => {
    const wrap = rule(primitives, '.dt-wrap');
    expect(wrap).toMatch(/max-height:\s*var\(--table-max-h\)/);
    expect(wrap).toMatch(/overflow:\s*auto/);
    expect(tokens).toMatch(/--table-max-h:\s*min\(/);
  });

  it('the column headers stay in view, with a fill so rows do not show through', () => {
    const head = rule(primitives, '.dt-wrap thead th');
    expect(head).toMatch(/position:\s*sticky/);
    expect(head).toMatch(/top:\s*0/);
    expect(rule(primitives, '.dt th')).toMatch(/background:/);
    expect(rule(primitives, '.dt-wrap .ranked thead th')).toMatch(/background:/);
  });

  it("Visits' day headings stick under the column headers, not under the page header", () => {
    const group = rule(data, '.visits-table .dt__group th');
    expect(group).toMatch(/top:\s*var\(--row-h-compact\)/);
    // On a phone the column headers are hidden, so the heading goes to the top.
    const phone = data.slice(data.indexOf('/* Phones: a row becomes a two-line card'));
    expect(phone).toMatch(/\.visits-table \.dt__group th \{\s*top:\s*0;/);
  });

  it('a screen-reader-only chart table is never a tab stop', () => {
    const source = readFileSync(
      fileURLToPath(new URL('../components/ui/data.tsx', import.meta.url)),
      'utf8',
    );
    expect(source).toMatch(/closest\('\.sr-only'\)/);
  });

  it('every data table in the app sits in a TableScroll', () => {
    const root = fileURLToPath(new URL('..', import.meta.url));
    const files = (readdirSync(root, { recursive: true }) as string[]).filter(
      (f) => f.endsWith('.tsx') && !f.endsWith('.test.tsx'),
    );
    const offenders = files.filter((f) => {
      const source = readFileSync(join(root, f), 'utf8');
      // A dialog scrolls as a whole; its short key table needs no box of its own.
      const tables = (source.match(/<table className="(dt|ranked)\b(?![^"]*help__keys)/g) ?? [])
        .length;
      return tables > 0 && !source.includes('<TableScroll');
    });
    expect(files.length, 'the scan must see the sources').toBeGreaterThan(20);
    expect(offenders).toEqual([]);
  });
});
