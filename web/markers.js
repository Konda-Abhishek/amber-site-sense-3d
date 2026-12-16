// Reads the printed shelf markers (ArUco 4x4_50) ON the phone: no picture leaves it, only the marker number.
// Needs vendor/aruco-cv.js, vendor/aruco.js and vendor/aruco-4x4-50.js. Only exact patterns count: a wrong shelf is
// worse than none.
const ShelfMarkers = (() => {
  let det = null;
  // Grey copy at 1/step size, stretched to full contrast (dim shelves).
  function grey(img, step) {
    const w = Math.floor(img.width / step), h = Math.floor(img.height / step), out = new Uint8ClampedArray(w * h * 4), g = new Uint8Array(w * h), hist = new Uint32Array(256), d = img.data;
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      let s = 0;
      for (let j = 0; j < step; j++) for (let i = 0; i < step; i++) { const k = ((y * step + j) * img.width + x * step + i) * 4; s += d[k] * 77 + d[k + 1] * 150 + d[k + 2] * 29; }
      const v = (s / (step * step)) >> 8; g[y * w + x] = v; hist[v]++;
    }
    const cut = w * h * 0.005; let lo = 0, hi = 255;
    for (let n = 0; lo < 255 && (n += hist[lo]) < cut; lo++);
    for (let n = 0; hi > 0 && (n += hist[hi]) < cut; hi--);
    const gain = 255 / Math.max(30, hi - lo);
    for (let i = 0; i < g.length; i++) { const v = (g[i] - lo) * gain; out[i * 4] = out[i * 4 + 1] = out[i * 4 + 2] = v; out[i * 4 + 3] = 255; }
    return { width: w, height: h, data: out };
  }
  // ids in one picture, largest marker first (the shelf you are standing at)
  function find(img) {
    det = det || new AR.Detector({ dictionaryName: "KAYA_4X4_50", maxHammingDistance: 1 });
    for (const step of [1, 2, 3, 4]) { // smaller copies average out shake and noise
      const hits = det.detect(grey(img, step));
      if (hits.length) {
        const size = (m) => Math.hypot(m.corners[0].x - m.corners[2].x, m.corners[0].y - m.corners[2].y);
        return hits.sort((a, b) => size(b) - size(a)).map((m) => m.id);
      }
    }
    return [];
  }
  return { find };
})();
