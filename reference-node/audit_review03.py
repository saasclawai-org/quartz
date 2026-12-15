import gzip,json,hashlib,struct,collections,sys,threading,tempfile,os
from concurrent.futures import ThreadPoolExecutor
from quartz.blockchain import Block,BlockHeader,Transaction
from quartz.consensus import ConsensusEngine
from quartz.sqlite_store import SQLiteChainStore,LazyBlockList

def sha(x): return hashlib.sha256(x).digest()
def hdr(b):
 h=b['header']; return sha(struct.pack('<I32s32sIII',h['version'],bytes.fromhex(h['prev_block_hash']),bytes.fromhex(h['merkle_root']),h['timestamp'],h['difficulty_target'],h['nonce']&0xffffffff)).hex()
def txid(t):
 x=bytes([t['version'],len(t['inputs'])]); x+=b''.join(bytes.fromhex(i['prev_hash'])+bytes([i['idx']])+bytes.fromhex(i['sig']+i['pubkey']) for i in t['inputs']); x+=bytes([len(t['outputs'])]); x+=b''.join(struct.pack('<Q',o['amount'])+bytes.fromhex(o['script']) for o in t['outputs']); d=bytes.fromhex(t['data']); return sha(x+struct.pack('<IH',t['locktime'],len(d))+d)
def merkle(ids):
 while len(ids)>1: ids=[sha(ids[i]+ids[min(i+1,len(ids)-1)]) for i in range(0,len(ids),2)]
 return ids[0].hex() if ids else '00'*32
def replay(bs,idx):
 u={}; seen=set(); dup=over=missing=overspend=mr=badheight=txs=0
 for height,j in enumerate(idx):
  b=bs[j]; ids=[]
  for k,t in enumerate(b['txs']):
   tid=txid(t); ids.append(tid); txs+=1; dup+=tid in seen; seen.add(tid)
   if k==0: badheight+=int(t['inputs'][0]['prev_hash'][:8],16)!=height
   else:
    total=0
    for i in t['inputs']:
     v=u.pop((bytes.fromhex(i['prev_hash']),i['idx']),None); missing+=v is None; total+=v[0] if v else 0
    overspend+=sum(o['amount'] for o in t['outputs'])>total
   for n,o in enumerate(t['outputs']):
    key=tid,n; over+=key in u; u[key]=(o['amount'],o['script'])
  mr+=merkle(ids)!=b['header']['merkle_root']
 bal=collections.Counter()
 for a,s in u.values(): bal[bytes.fromhex(s).decode('ascii')]+=a
 return dict(txs=txs,utxos=len(u),supply=sum(bal.values()),dup=dup,over=over,missing=missing,overspend=overspend,merkle=mr,badheight=badheight,balances=dict(bal))
def snapshot(path):
 raw=gzip.open(path,'rb').read(); d=json.loads(raw); bs=d['blocks']; hashes=[hdr(b) for b in bs]; lookup={h:i for i,h in enumerate(hashes)}; assert len(lookup)==len(bs); idx=[]; j=len(bs)-1
 while True:
  idx.append(j); p=bs[j]['header']['prev_block_hash'];
  if p=='00'*32: break
  j=lookup[p]; assert j not in idx
 idx.reverse(); excluded=sorted(set(range(len(bs)))-set(idx)); full=replay(bs,range(len(bs))); main=replay(bs,idx)
 result=dict(sha256=hashlib.sha256(raw).hexdigest(),genesis=hashes[0],tip=hashes[-1],blocks=len(bs),ancestry=len(idx),broken=[i for i in range(1,len(bs)) if bs[i]['header']['prev_block_hash']!=hashes[i-1]],excluded=excluded,full=full,main=main,official=d['balances'],synthetic=len(d['synthetic_utxos']),excluded_rows=[dict(index=i,hash=hashes[i],parent=bs[i]['header']['prev_block_hash'],timestamp=bs[i]['header']['timestamp'],amount=sum(o['amount'] for t in bs[i]['txs'] for o in t['outputs'])) for i in excluded]); print(json.dumps(result)); return result

def mine(parent,height,tag):
 b=Block(BlockHeader(prev_block_hash=parent.header.hash if parent else bytes(32),timestamp=1797332200+height,difficulty_target=4),[Transaction.coinbase(bytes([tag])*6,4200000000,height,payout_addr=['R8kfauVUExPnQdKoFeFVMAFyyrSCks3BVg','Qq82MvBbjUwhQ3BjD7Z9Rs8XGSc1JZmWgi'][tag%2])]); b.build_header()
 while int.from_bytes(b.header.hash,'big')>=1<<252: b.header.nonce+=1
 return b

def race(sqlite=False,locked=False):
 with tempfile.TemporaryDirectory() as tmp:
  genesis=mine(None,0,0); store=SQLiteChainStore(os.path.join(tmp,'chain.db')) if sqlite else None; blocks=LazyBlockList(store) if store else []; blocks.append(genesis); e=ConsensusEngine(blocks,{},4,retarget_period=144); a,b=mine(genesis,1,1),mine(genesis,1,2); barrier=threading.Barrier(2); orig=e.validate_new_block; lock=threading.RLock()
  if not locked:
   def sync_validate(block):
    result=orig(block); barrier.wait(timeout=5); return result
   e.validate_new_block=sync_validate
  def submit(block):
   if locked:
    barrier.wait(timeout=5)
    with lock: return e.accept_block(block)
   return e.accept_block(block)
  with ThreadPoolExecutor(2) as pool: results=list(pool.map(submit,[a,b]))
  broken=sum(blocks[i].header.prev_block_hash!=blocks[i-1].header.hash for i in range(1,len(blocks))); out=dict(sqlite=sqlite,locked=locked,results=results,blocks=len(blocks),broken=broken,utxos=len(e.utxo_set)); print(out)
  assert (len(blocks),broken)==((2,0) if locked else (3,1))
  if store: store.close()
if __name__=='__main__':
 if len(sys.argv)>1: snapshot(sys.argv[1])
 else:
  for sqlite in (False,True):
   for locked in (False,True): race(sqlite,locked)
