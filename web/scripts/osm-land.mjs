// OpenStreetMap land polygons for a region, read straight from the shapefile (ADR-0041).
//
// land-polygons-split-4326 is 1.3 GB of polygons cut into a grid with a slight overlap. The
// index (.shx) gives each record's offset; each record starts with its bounding box, so a
// region reads only its own records. Polygon records (type 5): outer rings are clockwise,
// holes counter-clockwise, in the order the format guarantees.

import { closeSync, existsSync, openSync, readFileSync, readSync, writeFileSync } from 'node:fs';

export class OsmLand {
  constructor(dir) {
    const shx = readFileSync(`${dir}/land_polygons.shx`);
    this.fd = openSync(`${dir}/land_polygons.shp`, 'r');
    const n = (shx.length - 100) / 8;
    this.offsets = new Float64Array(n);
    this.lengths = new Float64Array(n);
    for (let i = 0; i < n; i += 1) {
      this.offsets[i] = shx.readInt32BE(100 + i * 8) * 2;
      this.lengths[i] = shx.readInt32BE(104 + i * 8) * 2;
    }
    // Each record's box costs a read of its own; they are kept beside the shapefile.
    const cache = `${dir}/land_polygons.boxes`;
    if (existsSync(cache) && readFileSync(cache).length === n * 32) {
      const raw = readFileSync(cache);
      this.boxes = new Float64Array(raw.buffer, raw.byteOffset, n * 4).slice();
    } else {
      this.boxes = new Float64Array(n * 4);
      const head = Buffer.alloc(44);
      for (let i = 0; i < n; i += 1) {
        readSync(this.fd, head, 0, 44, this.offsets[i] + 8);
        for (let k = 0; k < 4; k += 1) this.boxes[i * 4 + k] = head.readDoubleLE(4 + k * 8);
      }
      writeFileSync(cache, Buffer.from(this.boxes.buffer));
    }
    this.count = n;
  }

  /** GeoJSON polygons whose box meets `[west, south, east, north]` (degrees). */
  polygons([w, s, e, n]) {
    const out = [];
    for (let i = 0; i < this.count; i += 1) {
      const b = i * 4;
      if (
        this.boxes[b] > e ||
        this.boxes[b + 2] < w ||
        this.boxes[b + 1] > n ||
        this.boxes[b + 3] < s
      ) {
        continue;
      }
      const buf = Buffer.alloc(this.lengths[i]);
      readSync(this.fd, buf, 0, buf.length, this.offsets[i] + 8);
      if (buf.readInt32LE(0) !== 5) continue;
      const parts = buf.readInt32LE(36);
      const points = buf.readInt32LE(40);
      const starts = [];
      for (let p = 0; p < parts; p += 1) starts.push(buf.readInt32LE(44 + p * 4));
      starts.push(points);
      const base = 44 + parts * 4;
      const rings = [];
      for (let p = 0; p < parts; p += 1) {
        const ring = [];
        for (let k = starts[p]; k < starts[p + 1]; k += 1) {
          ring.push([buf.readDoubleLE(base + k * 16), buf.readDoubleLE(base + k * 16 + 8)]);
        }
        rings.push(ring);
      }
      // Clockwise (negative signed area in x-east, y-north) starts a polygon; the rest are holes.
      const polygons = [];
      for (const ring of rings) {
        let a = 0;
        for (let k = 1; k < ring.length; k += 1) {
          a += ring[k - 1][0] * ring[k][1] - ring[k][0] * ring[k - 1][1];
        }
        if (a < 0 || polygons.length === 0) polygons.push([ring]);
        else polygons[polygons.length - 1].push(ring);
      }
      for (const coordinates of polygons) out.push({ type: 'Polygon', coordinates });
    }
    return out;
  }

  close() {
    closeSync(this.fd);
  }
}
