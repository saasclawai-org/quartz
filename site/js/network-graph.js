/* Quartz live network graph — shared by index.html + network.html.
   Gentle motion: per-node drift (RAF) + seed pulse (CSS).
   Honors prefers-reduced-motion. One script renders both pages. */
var SEED = {x:500, y:310};
var GW   = {x:630, y:235};
var _drift = [];
var _reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;'); }

async function load(){
  try{
    var trio = await Promise.all([
      fetch('/api/v1/info').then(function(r){return r.json();}),
      fetch('/api/v1/miners/active').then(function(r){return r.json();}),
      fetch('/api/v1/nodes').then(function(r){return r.json();})
    ]);
    var info = trio[0];
    var miners = Array.isArray(trio[1]) ? trio[1] : ((trio[1] && trio[1].miners) || []);
    var reg = (trio[2] && trio[2].nodes) || [];
    draw(info, miners, reg, (trio[2] && trio[2].mesh_edges) || []);
  }catch(e){
    var u = document.getElementById('nlg-updated');
    if(u) u.textContent = 'chain data unavailable — retrying…';
  }
}

function draw(info, miners, reg, meshEdges){
  var h = info.height || 0, diff = info.difficulty || 0,
      sup = Math.round(info.total_supply_qz || 0),
      netH = info.network_hashrate_est || 0;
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
  // edges first (nodes drawn on top)
  if(!freshGw){
    parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+GW.x+'" y2="'+GW.y+'" stroke="#2a2a3e" stroke-width="2"/>');
  }
  var minerPos = {};
  miners.forEach(function(m,i){
    var a = (-90 + i*(360/N)) * Math.PI/180;
    var x = SEED.x + 255*Math.cos(a), y = SEED.y + 255*Math.sin(a);
    minerPos[(m.address||'').slice(0,10)] = {x:x, y:y};
    var si = servedBy[(m.address||'').slice(0,10)];
    var sx = (si !== undefined) ? regPos[si].x : SEED.x;
    var sy = (si !== undefined) ? regPos[si].y : SEED.y;
    parts.push('<line x1="'+sx+'" y1="'+sy+'" x2="'+x+'" y2="'+y+'" stroke="#2a2a3e" stroke-width="1.2" opacity="0.7"/>');
  });
  // ESP-NOW mesh relay edges (2026-12-13) — dashed miner↔miner links:
  // (relayer, finder) pairs nodes observed while accepting mesh-relayed
  // finds. Merged across nodes (reg[].edges + the serving node's own
  // mesh_edges); deduped; both endpoints must be on the map.
  var seenEdge = {};
  var allEdges = (meshEdges || []).slice();
  reg.forEach(function(n){ (n.edges||[]).forEach(function(e){ allEdges.push(e); }); });
  allEdges.forEach(function(e){
    var rk = (e.relayer||'').slice(0,10), fk = (e.finder||'').slice(0,10);
    if (!rk || !fk || rk === fk) return;
    var ek = rk < fk ? rk+'|'+fk : fk+'|'+rk;
    if (seenEdge[ek]) return;
    var rp = minerPos[rk], fp = minerPos[fk];
    if (!rp || !fp) return;
    seenEdge[ek] = 1;
    parts.push('<line x1="'+rp.x+'" y1="'+rp.y+'" x2="'+fp.x+'" y2="'+fp.y+'" stroke="#9d4edd" stroke-width="1" stroke-dasharray="4,4" opacity="0.5"/>');
  });
  reg.forEach(function(n,i){
    parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+regPos[i].x+'" y2="'+regPos[i].y+'" stroke="#2a2a3e" stroke-width="1.6"/>');
  });
  // miners — each a drifting group (circle + labels move together)
  miners.forEach(function(m,i){
    var a = (-90 + i*(360/N)) * Math.PI/180;
    var x = SEED.x + 255*Math.cos(a), y = SEED.y + 255*Math.sin(a);
    var r = Math.min(9 + Math.max(0,(m.hashrate||20)-20)*0.45, 40);  /* cap: a fake self-report painted a 45k-px gray circle over the graph (incident 2026-12-14) */
    var col = m.last_submit_ago_s < 120 ? '#00d4aa' : (m.last_submit_ago_s < 600 ? '#f59e0b' : '#64748b');
    parts.push('<g class="nlg-drift" data-hx="'+x+'" data-hy="'+y+'" data-amp="4">'
      +'<circle cx="0" cy="0" r="'+r+'" fill="'+col+'" opacity="0.9"/>'
      +'<text x="0" y="'+(r+15)+'" text-anchor="middle" font-size="12" fill="#8888a0">'+esc((m.address||'').slice(0,10))+'…</text>'
      +'<text x="0" y="'+(r+29)+'" text-anchor="middle" font-size="10.5" fill="#8888a0" opacity="0.85">'+(m.blocks_found||0)+' blocks · '+(m.hashrate||0)+' H/s</text>'
      +'</g>');
  });
  // registered nodes (self-reported beacon, anonymous) — inner ring
  var RN = Math.max(reg.length, 1);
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
