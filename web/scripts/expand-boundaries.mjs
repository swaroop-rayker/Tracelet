// Writes each boundary file's plain JSON and gzip from its committed Brotli (ADR-0041).
//
//   node scripts/expand-boundaries.mjs
//
// Only the .br files are committed (the three copies of every file would be about 115 MB a
// build; Brotli alone is about 19 MB, and nothing is lost). The image build runs this before
// Vite copies public/ into the site, so Caddy has all three to choose from; the dev server
// decompresses on request instead (vite.config.ts). Idempotent: a file already written from
// the same Brotli is left alone.

import { existsSync, readFileSync, readdirSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { brotliDecompressSync, gzipSync } from 'node:zlib';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', 'public', 'geo');

function* brotliFiles(dir) {
  for (const entry of readdirSync(dir)) {
    const path = join(dir, entry);
    if (statSync(path).isDirectory()) yield* brotliFiles(path);
    else if (entry.endsWith('.json.br')) yield path;
  }
}

let written = 0;
let files = 0;
if (existsSync(root)) {
  for (const br of brotliFiles(root)) {
    files += 1;
    const json = br.slice(0, -3);
    const gz = `${json}.gz`;
    const brTime = statSync(br).mtimeMs;
    if (existsSync(json) && existsSync(gz) && statSync(json).mtimeMs >= brTime) continue;
    const raw = brotliDecompressSync(readFileSync(br));
    writeFileSync(json, raw);
    writeFileSync(gz, gzipSync(raw, { level: 9 }));
    written += 1;
  }
}
console.log(`boundaries: ${String(files)} files, ${String(written)} expanded`);
