var SEED = {x:500, y:310};
    var GW   = {x:630, y:235};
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
        draw(info, miners, reg);
      }catch(e){
        document.getElementById('nlg-updated').textContent = 'chain data unavailable — retrying…';
      }
    }
    function draw(info, miners, reg){
      var h = info.height || 0, diff = info.difficulty || 0,
          sup = Math.round(info.total_supply_qz || 0),
          netH = info.network_hashrate_est || 0;
      var online = miners.filter(function(m){ return m.last_submit_ago_s < 120; }).length;
      var freshGw = reg.some(function(n){ return n.role === 'gateway' && n.last_seen_ago_s < 150; });
      document.getElementById('nlg-stats').innerHTML =
        '<div class="nlg-stat"><b>'+h+'</b><span>block height</span></div>'+
        '<div class="nlg-stat"><b>'+diff+'</b><span>difficulty (bits)</span></div>'+
        '<div class="nlg-stat"><b>'+sup.toLocaleString()+'</b><span>supply QZ (testnet)</span></div>'+
        '<div class="nlg-stat"><b>'+netH+' H/s</b><span>fleet hashrate (est)</span></div>'+
        '<div class="nlg-stat"><b>'+online+'/'+miners.length+'</b><span>miners active</span></div>'+
        '<div class="nlg-stat"><b>'+reg.length+'</b><span>nodes registered</span></div>';
      var parts = [];
      var N = Math.max(miners.length, 1);
      // edges first (nodes drawn on top)
      parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+GW.x+'" y2="'+GW.y+'" stroke="#2a2a3e" stroke-width="2"/>');
      miners.forEach(function(m,i){
        var a = (-90 + i*(360/N)) * Math.PI/180;
        var x = SEED.x + 255*Math.cos(a), y = SEED.y + 255*Math.sin(a);
        parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+x+'" y2="'+y+'" stroke="#2a2a3e" stroke-width="1.2" opacity="0.7"/>');
      });
      // miner nodes
      miners.forEach(function(m,i){
        var a = (-90 + i*(360/N)) * Math.PI/180;
        var x = SEED.x + 255*Math.cos(a), y = SEED.y + 255*Math.sin(a);
        var r = 9 + Math.max(0,(m.hashrate||20)-20)*0.45;
        var col = m.last_submit_ago_s < 120 ? '#00d4aa' : (m.last_submit_ago_s < 600 ? '#f59e0b' : '#64748b');
        parts.push('<circle cx="'+x+'" cy="'+y+'" r="'+r+'" fill="'+col+'" opacity="0.9"/>');
        parts.push('<text x="'+x+'" y="'+(y+r+15)+'" text-anchor="middle" font-size="12" fill="#8888a0">'+esc((m.address||'').slice(0,10))+'…</text>');
        parts.push('<text x="'+x+'" y="'+(y+r+29)+'" text-anchor="middle" font-size="10.5" fill="#8888a0" opacity="0.85">'+(m.blocks_found||0)+' blocks · '+(m.hashrate||0)+' H/s</text>');
      });
      // registered nodes (self-reported beacon, anonymous) — inner ring
      var RN = Math.max(reg.length, 1);
      reg.forEach(function(n,i){
        var a = (-90 + i*(360/RN)) * Math.PI/180;
        var x = SEED.x + 150*Math.cos(a), y = SEED.y + 150*Math.sin(a);
        var col = n.role === 'gateway' ? '#9d4edd' : '#4d9ded';
        var fresh = n.last_seen_ago_s < 150;
        parts.push('<line x1="'+SEED.x+'" y1="'+SEED.y+'" x2="'+x+'" y2="'+y+'" stroke="#2a2a3e" stroke-width="1.6"/>');
        parts.push('<circle cx="'+x+'" cy="'+y+'" r="15" fill="'+col+'" opacity="'+(fresh?0.92:0.45)+'"/>');
        parts.push('<text x="'+x+'" y="'+(y+31)+'" text-anchor="middle" font-size="12" fill="#c9a6ee">node '+esc((n.node_id||'').slice(0,8))+'</text>');
        parts.push('<text x="'+x+'" y="'+(y+45)+'" text-anchor="middle" font-size="10.5" fill="#8888a0" opacity="0.9">'+esc(n.role||'')+' · h '+(n.height||0)+(fresh?' ✓':' (stale)')+'</text>');
      });
      // gateway placeholder — shown only until a fresh registered gateway exists
      if(!freshGw){
      parts.push('<circle cx="'+GW.x+'" cy="'+GW.y+'" r="20" fill="#9d4edd" opacity="0.9"/>');
      parts.push('<text x="'+GW.x+'" y="'+(GW.y-40)+'" text-anchor="middle" font-size="13" fill="#c9a6ee">gateway node</text>');
      parts.push('<text x="'+GW.x+'" y="'+(GW.y-25)+'" text-anchor="middle" font-size="11" fill="#8888a0">tip-verified · anonymous</text>');
      }
      // seed node
      parts.push('<circle cx="'+SEED.x+'" cy="'+SEED.y+'" r="30" fill="#00d4aa"/>');
      parts.push('<text x="'+SEED.x+'" y="'+(SEED.y+54)+'" text-anchor="middle" font-size="13" fill="#e4e4ef">seed node</text>');
      parts.push('<text x="'+SEED.x+'" y="'+(SEED.y-44)+'" text-anchor="middle" font-size="12" fill="#00d4aa">height '+h+'</text>');
      document.getElementById('nlg-svg').innerHTML = parts.join('');
      document.getElementById('nlg-updated').textContent = 'updated '+new Date().toISOString().slice(11,19)+' UTC · refreshes every 30s';
    }
    setInterval(load, 30000);
    load();
