/* Quartz live network graph — shared by index.html + network.html.
   Gentle motion: per-node drift (RAF) + seed pulse (CSS).
   Honors prefers-reduced-motion. One script renders both pages.
   2026-12-30: coordinators get their own node type (gold hexagon on their
   own ring, gold link to the seed, gold relay edges); addresses are
   abbreviated to the shortest prefix that is still unique (>= 4 chars),
   full address in the hover tooltip; stale miners drop their stats line
   (it lives in the tooltip too). */
var SEED = {x:500, y:310};
var GW   = {x:630, y:235};
var COORD_R = 185;            /* coordinator ring radius (nodes: 150, miners: 255) */
var COORD_COL = '#f5c542';
var _drift = [];
var _reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;'); }

/* Shortest address prefix (>= 4 chars) that is unique among the displayed
   addresses: "QtB8…" instead of "QtB8hmWprDg…". */
function shortAddr(addr, all){
  var a = String(addr||'');
  for(var n = 4; n < a.length; n++){
    var p = a.slice(0, n), c = 0;
    for(var i = 0; i < all.length; i++){ if(String(all[i]||'').slice(0, n) === p) c++; }
    if(c === 1) return p;
  }
  return a;
}

function agoText(s){
  if(!isFinite(s)) return 'never seen here';
  if(s < 120) return '<2 min ago';
  if(s < 5400) return Math.round(s/60)+' min ago';
  return Math.round(s/3600)+' h ago';
}

/* Regular-hexagon points, flat top, centred on 0,0 */
function hexPts(r){
  var pts = [];
  for(var k = 0; k < 6; k++){
    var a = Math.PI/3*k - Math.PI/6;
    pts.push((r*Math.cos(a)).toFixed(1)+','+(r*Math.sin(a)).toFixed(1));
  }
  return pts.join(' ');
}

/* Legend row between the graph and the "updated" line (built once). */
function ensureLegend(hasCoord){
  var up = document.getElementById('nlg-updated');
  if(!up || !up.parentNode || document.getElementById('nlg-legend')) return;
  function dot(col, label, size){
    var d = size || 10;
    return '<span style="display:inline-flex;align-items:center;gap:5px"><i style="display:inline-block;width:'+d+'px;height:'+d+'px;border-radius:50%;background:'+col+'"></i>'+label+'</span>';
  }
  function hex(col, label){
    return '<span style="display:inline-flex;align-items:center;gap:6px"><i style="display:inline-block;width:8px;height:8px;background:'+col+';transform:rotate(45deg)"></i>'+label+'</span>';
  }
  function dash(col, label){
    return '<span style="display:inline-flex;align-items:center;gap:5px"><i style="display:inline-block;width:18px;height:0;border-top:1px dashed '+col+'"></i>'+label+'</span>';
  }
  var lg = document.createElement('div');
  lg.id = 'nlg-legend';
  lg.setAttribute('style', 'display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12px;color:#8888a0;margin-top:6px');
  lg.innerHTML =
      dot('#00d4aa', 'miner, active') +
      dot('#f59e0b', 'miner, recent') +
      dot('#64748b', 'miner, stale') +
      (hasCoord ? hex(COORD_COL, 'coordinator (anchor)') : '') +
      dot('#4d9ded', 'node') +
      dot('#9d4edd', 'gateway') +
      dot('#00d4aa', 'seed', 14) +
      dash('#9d4edd', 'mesh relay') +
      (hasCoord ? dash(COORD_COL, 'relayed via coordinator') : '');
  up.parentNode.insertBefore(lg, up);
}

async function load(){
  try{
    var trio = await Promise.all([
      fetch('/api/v1/info').then(function(r){return r.json();}),
      fetch('/api/v1/miners/active').then(function(r){return r.json();}),
      fetch('/api/v1/nodes').then(function(r){return r.json();}),
      /* coordinator list (2026-12-29 endpoint) — optional: a failure must
         never take the graph down */
      fetch('/api/v1/coordinators').then(function(r){return r.json();}).catch(function(){return {};})
    ]);
    var info = trio[0];
    var miners = Array.isArray(trio[1]) ? trio[1] : ((trio[1] && trio[1].miners) || []);
    var reg = (trio[2] && trio[2].nodes) || [];
    var coords = (trio[3] && trio[3].coordinators) || [];
    draw(info, miners, reg, (trio[2] && trio[2].mesh_edges) || [], Array.isArray(coords) ? coords : []);
  }catch(e){
    var u = document.getElementById('nlg-updated');
    if(u) u.textContent = 'chain data unavailable — retrying…';
  }
}

function draw(info, minersAll, reg, meshEdges, coordinators){
  var h = info.height || 0, diff = info.difficulty || 0,
      sup = Math.round(info.total_supply_qz || 0),
      netH = info.network_hashrate_est || 0;
  /* Coordinators are their own node type: take them off the miner ring. A
     coordinator that never polled this node still gets a node. */
  var coordSet = {};
  (coordinators || []).forEach(function(c){ if(c) coordSet[c] = 1; });
  var miners = [], coords = [];
  minersAll.forEach(function(m){ (coordSet[m.address || ''] ? coords : miners).push(m); });
  (coordinators || []).forEach(function(c){
    if(c && !coords.some(function(m){ return m.address === c; }))
      coords.push({address: c, hashrate: 0, blocks_found: 0, last_submit_ago_s: Infinity});
  });
  var allAddr = miners.concat(coords).map(function(m){ return m.address || ''; });
  var _lbl = {};
  function lbl(addr){
    var a = addr || '';
    if(!(a in _lbl)) _lbl[a] = esc(shortAddr(a, allAddr)) + '…';
    return _lbl[a];
  }
  ensureLegend(coords.length > 0);
  var online = miners.filter(function(m){ return m.last_submit_ago_s < 120; }).length;
  var freshGw = reg.some(function(n){ return n.role === 'gateway' && n.last_seen_ago_s < 150; });
  var stats = document.getElementById('nlg-stats');
  if(stats) stats.innerHTML =
    '<div class="nlg-stat"><b>'+h+'</b><span>block height</span></div>'+
    '<div class="nlg-stat"><b>'+diff+'</b><span>difficulty (bits)</span></div>'+
    '<div class="nlg-stat"><b>'+sup.toLocaleString()+'</b><span>supply QZ (testnet)</span></div>'+
    '<div class="nlg-stat"><b>'+netH+' H/s</b><span>fleet hashrate (est)</span></div>'+
    '<div class="nlg-stat"><b>'+online+'/'+miners.length+'</b><span>miners active</span></div>'+
    '<div class="nlg-stat"><b>'+reg.length+'</b><span>nodes registered</span></div>';
  var svg = document.getElementById('nlg-svg');
  if(!svg) return;
  var parts = [];
  var N = Math.max(miners.length, 1);
  var RN = Math.max(reg.length, 1);
  var CN = Math.max(coords.length, 1);
  // registered node positions (deterministic ring) + served-miner map:
  // nodes report their miner fleet in the beacon (addr prefixes), so the
  // graph draws which miners hang off which node. Unclaimed miners draw
  // as seed leaves (direct-to-seed mining).
  var regPos = [];
  var servedBy = {};
  reg.forEach(function(n,i){
    var a = (-90 + i*(360/RN)) * Math.PI/180;
    regPos.push({x: SEED.x + 150*Math.cos(a), y: SEED.y + 150*Math.sin(a)});
    (n.miners || []).forEach(function(mm){ servedBy[mm.addr] = i; });
  });
  // every drawn wallet → position (keyed by the 10-char prefix the relay
  // edges use). Coordinators sit on their own ring; the first slot is the
  // upper-left, clear of the node ring (top/bottom for 1–2 nodes).
  var pos = {};
  coords.forEach(function(c,i){
    var a = (-135 + i*(360/CN)) * Math.PI/180;
    pos[(c.address||'').slice(0,10)] = {x: SEED.x + COORD_R*Math.cos(a), y: SEED.y + COORD_R*Math.sin(a), coord: true};
  });
  miners.forEach(function(m,i){
    var a = (-90 + i*(360/N)) * Math.PI/180;
    pos[(m.address||'').slice(0,10)] = {x: SEED.x + 255*Math.cos(a), y: SEED.y + 255*Math.sin(a)};
  });
  // ESP-NOW mesh relay edges (2026-12-13) — dashed miner↔miner links:
  // (relayer, finder) pairs nodes observed while accepting mesh-relayed
  // finds. Merged across nodes (reg[].edges + the serving node's own
  // mesh_edges); deduped; both endpoints must be on the map. An edge with
  // a coordinator at either end is a "relayed via coordinator" link.
  var seenEdge = {};
  var edgeList = [];
  var allEdges = (meshEdges || []).slice();
  reg.forEach(function(n){ (n.edges||[]).forEach(function(e){ allEdges.push(e); }); });
  allEdges.forEach(function(e){
    var rk = (e.relayer||'').slice(0,10), fk = (e.finder||'').slice(0,10);
    if (!rk || !fk || rk === fk) return;
    var ek = rk < fk ? rk+'|'+fk : fk+'|'+rk;
    if (seenEdge[ek]) return;
    var rp = pos[rk], fp = pos[fk];
    if (!rp || !fp) return;
    seenEdge[ek] = 1;
    edgeList.push({rp: rp, fp: fp, viaCoord: !!(rp.coord || fp.coord), relayer: rk});
  });
  // edges first (nodes drawn on top)
  if(!freshGw){
    parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+GW.x+'" y2="'+GW.y+'" stroke="#2a2a3e" stroke-width="2"/>');
  }
  miners.forEach(function(m,i){
    var a = (-90 + i*(360/N)) * Math.PI/180;
    var x = SEED.x + 255*Math.cos(a), y = SEED.y + 255*Math.sin(a);
    var si = servedBy[(m.address||'').slice(0,10)];
    var sx = (si !== undefined) ? regPos[si].x : SEED.x;
    var sy = (si !== undefined) ? regPos[si].y : SEED.y;
    parts.push('<line x1="'+sx+'" y1="'+sy+'" x2="'+x+'" y2="'+y+'" stroke="#2a2a3e" stroke-width="1.2" opacity="0.7"/>');
  });
  // coordinators fetch work from the seed and hand in their cluster's finds
  coords.forEach(function(c){
    var p = pos[(c.address||'').slice(0,10)];
    parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+p.x+'" y2="'+p.y+'" stroke="'+COORD_COL+'" stroke-width="1.6" opacity="0.75"/>');
  });
  edgeList.forEach(function(e){
    parts.push(e.viaCoord
      ? '<line x1="'+e.rp.x+'" y1="'+e.rp.y+'" x2="'+e.fp.x+'" y2="'+e.fp.y+'" stroke="'+COORD_COL+'" stroke-width="1.5" stroke-dasharray="6,3" opacity="0.85"/>'
      : '<line x1="'+e.rp.x+'" y1="'+e.rp.y+'" x2="'+e.fp.x+'" y2="'+e.fp.y+'" stroke="#9d4edd" stroke-width="1" stroke-dasharray="4,4" opacity="0.5"/>');
  });
  reg.forEach(function(n,i){
    parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+regPos[i].x+'" y2="'+regPos[i].y+'" stroke="#2a2a3e" stroke-width="1.6"/>');
  });
  // miners — each a drifting group (circle + labels move together).
  // Label = unique short prefix; full address + stats in the tooltip.
  // Stale miners (>10 min silent) carry no stats line — keeps the ring legible.
  miners.forEach(function(m,i){
    var a = (-90 + i*(360/N)) * Math.PI/180;
    var x = SEED.x + 255*Math.cos(a), y = SEED.y + 255*Math.sin(a);
    var r = Math.min(9 + Math.max(0,(m.hashrate||20)-20)*0.45, 40);  /* cap: a fake self-report painted a 45k-px gray circle over the graph (incident 2026-12-14) */
    var col = m.last_submit_ago_s < 120 ? '#00d4aa' : (m.last_submit_ago_s < 600 ? '#f59e0b' : '#64748b');
    var stale = !(m.last_submit_ago_s < 600);
    parts.push('<g class="nlg-drift" data-hx="'+x+'" data-hy="'+y+'" data-amp="4">'
      +'<title>'+esc((m.address||'')+'\n'+(m.blocks_found||0)+' blocks · '+(m.hashrate||0)+' H/s\nlast submit '+agoText(m.last_submit_ago_s))+'</title>'
      +'<circle cx="0" cy="0" r="'+r+'" fill="'+col+'" opacity="0.9"/>'
      +'<text x="0" y="'+(r+15)+'" text-anchor="middle" font-size="12" fill="#8888a0">'+lbl(m.address)+'</text>'
      +(stale ? '' :
        '<text x="0" y="'+(r+29)+'" text-anchor="middle" font-size="10.5" fill="#8888a0" opacity="0.85">'+(m.blocks_found||0)+' blocks · '+(m.hashrate||0)+' H/s</text>')
      +'</g>');
  });
  // registered nodes (self-reported beacon, anonymous) — inner ring
  reg.forEach(function(n,i){
    var a = (-90 + i*(360/RN)) * Math.PI/180;
    var x = SEED.x + 150*Math.cos(a), y = SEED.y + 150*Math.sin(a);
    var col = n.role === 'gateway' ? '#9d4edd' : '#4d9ded';
    var fresh = n.last_seen_ago_s < 150;
    parts.push('<g class="nlg-drift" data-hx="'+x+'" data-hy="'+y+'" data-amp="3">'
      +'<circle cx="0" cy="0" r="15" fill="'+col+'" opacity="'+(fresh?0.92:0.45)+'"/>'
      +'<text x="0" y="31" text-anchor="middle" font-size="12" fill="#c9a6ee">node '+esc((n.node_id||'').slice(0,8))+'</text>'
      +'<text x="0" y="45" text-anchor="middle" font-size="10.5" fill="#8888a0" opacity="0.9">'+esc(n.role||'')+' · h '+(n.height||0)+(fresh?' ✓':' (stale)')+'</text>'
      +'</g>');
  });
  // coordinators (2026-12-30) — gold hexagon between the node and miner rings
  coords.forEach(function(c){
    var k = (c.address||'').slice(0,10);
    var p = pos[k];
    var links = 0;
    edgeList.forEach(function(e){ if(e.viaCoord && e.relayer === k) links++; });
    parts.push('<g class="nlg-drift" data-hx="'+p.x+'" data-hy="'+p.y+'" data-amp="3">'
      +'<title>'+esc('coordinator (anchor)\n'+(c.address||'')+'\nlast handed-in find '+agoText(c.last_submit_ago_s)+'\nrelayed links in the mesh window: '+links)+'</title>'
      +'<polygon points="'+hexPts(20)+'" fill="'+COORD_COL+'" opacity="0.95"/>'
      +'<polygon points="'+hexPts(11)+'" fill="none" stroke="#1a1a28" stroke-width="2"/>'
      +'<text x="0" y="-30" text-anchor="middle" font-size="12" font-weight="600" fill="'+COORD_COL+'">coordinator</text>'
      +'<text x="0" y="38" text-anchor="middle" font-size="12" fill="#8888a0">'+lbl(c.address)+'</text>'
      +'<text x="0" y="52" text-anchor="middle" font-size="10.5" fill="#8888a0" opacity="0.85">'+(links ? 'relaying '+links+' link'+(links > 1 ? 's' : '') : 'anchor · no relays yet')+'</text>'
      +'</g>');
  });
  // gateway placeholder — shown only until a fresh registered gateway exists
  if(!freshGw){
    parts.push('<g class="nlg-drift" data-hx="'+GW.x+'" data-hy="'+GW.y+'" data-amp="3">'
      +'<circle cx="0" cy="0" r="20" fill="#9d4edd" opacity="0.9"/>'
      +'<text x="0" y="-40" text-anchor="middle" font-size="13" fill="#c9a6ee">gateway node</text>'
      +'<text x="0" y="-25" text-anchor="middle" font-size="11" fill="#8888a0">tip-verified · anonymous</text>'
      +'</g>');
  }
  // seed — double pulse rings (CSS) + the solid node itself (drifting)
  parts.push('<circle class="nlg-pulse" cx="'+SEED.x+'" cy="'+SEED.y+'" r="30" fill="none" stroke="#00d4aa" stroke-width="1.5"/>');
  parts.push('<circle class="nlg-pulse nlg-pulse2" cx="'+SEED.x+'" cy="'+SEED.y+'" r="30" fill="none" stroke="#00d4aa" stroke-width="1.5"/>');
  parts.push('<g class="nlg-drift" data-hx="'+SEED.x+'" data-hy="'+SEED.y+'" data-amp="2">'
    +'<circle cx="0" cy="0" r="30" fill="#00d4aa"/>'
    +'<text x="0" y="54" text-anchor="middle" font-size="13" fill="#e4e4ef">seed node</text>'
    +'<text x="0" y="-44" text-anchor="middle" font-size="12" fill="#00d4aa">height '+h+'</text>'
    +'</g>');
  svg.innerHTML = parts.join('');
  // rebuild drift tracking — index-based phase/speed so a refresh never jumps
  _drift = [];
  var groups = svg.querySelectorAll('.nlg-drift');
  for (var gi=0; gi<groups.length; gi++){
    var g = groups[gi];
    _drift.push({
      el: g,
      hx: parseFloat(g.getAttribute('data-hx')),
      hy: parseFloat(g.getAttribute('data-hy')),
      amp: parseFloat(g.getAttribute('data-amp')) || 3,
      speed: 0.3 + (gi % 5) * 0.07,
      phase: gi * 2.39996
    });
  }
  var up = document.getElementById('nlg-updated');
  if(up) up.textContent = 'updated '+new Date().toISOString().slice(11,19)+' UTC · refreshes every 30s';
}

// gentle drift — nodes bob around their home positions
function nlgTick(ts){
  if(!_reduced){
    var t = ts/1000;
    for (var i=0;i<_drift.length;i++){
      var n = _drift[i];
      var dx = Math.sin(t*n.speed + n.phase) * n.amp;
      var dy = Math.cos(t*n.speed*0.8 + n.phase*1.3) * n.amp * 0.8;
      n.el.setAttribute('transform', 'translate('+(n.hx+dx).toFixed(1)+','+(n.hy+dy).toFixed(1)+')');
    }
  }
  requestAnimationFrame(nlgTick);
}
requestAnimationFrame(nlgTick);

setInterval(load, 30000);
load();
