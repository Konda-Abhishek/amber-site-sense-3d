// Challan proof, shared by the 3D site, the 2D map, Goods and Amber's answers.
// challanProof(el, id): where the item is + thumbnails of its two challans. openChallan(id): both challans, large, next to each other.
const isBox = (id) => /^[A-Z]{2}\d{4}$/.test(String(id || ""));
const proofMark = (p) => { const r = p.delivery_challan.row.map((v) => `${v * 100}%`); return `<i class="pf-row" style="left:${r[0]};top:${r[1]};width:${r[2]};height:${r[3]}"></i>`; };

async function challanProof(el, id) {
  if (!el) return;
  el.classList.add("pf"); el.dataset.id = id; el.innerHTML = '<div class="small muted">Loading challan…</div>';
  let p;
  try { p = await api(`/api/challans/${encodeURIComponent(id)}`); } catch { p = null; }
  if (el.dataset.id !== id) return; // another item was picked meanwhile
  if (!p) { el.innerHTML = '<div class="small muted">Challan could not be loaded.</div>'; return; }
  if (!p.box_challan) { el.innerHTML = '<div class="small muted">No challan on file for this item.</div>'; return; }
  el.innerHTML = `<div class="pf-says ${esc(p.status)}">${esc(p.where)}</div><div class="pf-thumbs">
    <button data-t="box"><span class="pf-pic"><img src="${esc(p.box_challan.image)}" alt=""></span><b>Box challan</b><small>${esc(p.box_challan.no)}</small></button>
    <button data-t="delivery"><span class="pf-pic"><img src="${esc(p.delivery_challan.image)}" alt=""></span><b>Main challan</b><small>Line ${p.delivery_challan.serial} of ${p.delivery_challan.boxes}</small></button></div>`;
  el.querySelectorAll("button").forEach((b) => (b.onclick = () => openChallan(id, p)));
}

async function openChallan(id, p = null) {
  try { p = p || (await api(`/api/challans/${encodeURIComponent(id)}`)); } catch { p = null; }
  let d = document.getElementById("pf-view");
  if (!d) { d = document.createElement("dialog"); d.id = "pf-view"; d.onclick = (ev) => { if (ev.target === d) d.close(); }; document.body.appendChild(d); }
  if (!p || !p.box_challan) {
    d.innerHTML = `<div class="pf-head"><h2>${esc(id)}</h2><button class="pf-x">Close</button></div><p>No challan on file for this item.</p>`;
  } else {
    const dc = p.delivery_challan, bc = p.box_challan;
    const sheet = (kind, name, no, img, mark) => `<figure class="pf-fig"><figcaption><b>${name}</b> <span class="muted">${esc(no)}</span> <a href="${esc(img)}" target="_blank" rel="noopener">Open full size</a></figcaption>
      <div class="pf-sheet pf-${kind}"><div class="pf-page"><img src="${esc(img)}" alt="${esc(`${name} ${no} for box ${p.id}`)}">${mark}</div></div></figure>`;
    d.innerHTML = `<div class="pf-head"><div><h2>${esc(p.title)} <span class="muted">${esc(p.id)}</span></h2></div><button class="pf-x">Close</button></div>
      <div class="pf-says ${esc(p.status)}">${esc(p.where)}</div>
      <div class="pf-body">${sheet("box", "Box challan", bc.no, bc.image, "")}${sheet("delivery", "Main challan", `${dc.no}, line ${dc.serial} of ${dc.boxes}`, dc.image, proofMark(p))}</div>
      <div class="pf-facts"><table><thead><tr><th></th><th>Challan</th><th>Site record</th><th></th></tr></thead><tbody>${p.checks.map((c) => `<tr><th>${esc(c.name)}</th><td>${esc(c.challan)}</td><td>${esc(c.record)}</td><td><span class="chip ${c.ok ? "ok" : p.status === "info" && c.name === "Place" ? "info" : "crit"}">${c.ok ? "Same" : p.status === "info" && c.name === "Place" ? "Waiting" : "Different"}</span></td></tr>`).join("")}</tbody></table>
        <dl><dt>Sent by</dt><dd>${esc(dc.sender)}</dd><dt>Date</dt><dd>${esc(dc.date)}</dd><dt>Vehicle</dt><dd>${esc(dc.vehicle)}</dd><dt>LR no</dt><dd>${esc(dc.lr_no)}</dd>${p.last_seen_time ? `<dt>Last seen</dt><dd>${esc(p.last_seen_time)}, ${esc(p.seen_by || "")}</dd>` : ""}</dl></div>`;
    // bring this box's line of the main challan into view (inside its own frame only)
    const im = d.querySelector(".pf-delivery img"), go = () => { const s = d.querySelector(".pf-delivery"), r = d.querySelector(".pf-row"); s.scrollTop = r.offsetTop - s.clientHeight / 2; s.scrollLeft = r.offsetLeft - 12; };
    if (im.complete) setTimeout(go); else im.onload = go;
  }
  d.querySelector(".pf-x").onclick = () => d.close();
  if (!d.open) d.showModal();
}
