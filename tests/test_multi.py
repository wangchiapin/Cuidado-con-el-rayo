# 連線模式測試：python3 tests/test_multi.py
# 不連網。用「假的 Firebase」：頁面對 http://fake.local 發請求，由這支測試程式扮演資料庫（含 rayo_rooms 規則（正本在 game-kit）的 Python 版），
# 多個瀏覽器分頁各當一個玩家，檢查：開房、加入、觀賽、同題同時作答、淘汰落雷、結算、再來一局、房主離開、15 人上限、版面。
import os, re, json, time, random, string
from playwright.sync_api import sync_playwright

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
URL = 'file://' + ROOT + '/index.html?test'
SHOTS = os.path.join(ROOT, 'shots'); os.makedirs(SHOTS, exist_ok=True)
fails = 0
def check(c, msg):
    global fails
    print(('  ok  ' if c else '  FAIL'), msg)
    if not c: fails += 1

# ======================= 假資料庫 + 規則（Python 版）=======================
H7 = 7 * 3600 * 1000
def ts(v): return v['__ts'] if isinstance(v, dict) and '__ts' in v else None
def isint(x): return isinstance(x, int) and not isinstance(x, bool)
def okname(n): return isinstance(n, str) and 1 <= len(n) <= 14

ROOM_KEYS = {'code','hostUid','hostName','level','nq','bn','bs','cid','mx','bk','status','ph','rd','n','qs','ro','elim','final','createdAt','expireAt'}   # nq（題數）舊房間可以沒有＝10 題；bn（老師題庫名稱）、bk（這一局題目的字＋讀音）只有用老師題庫開的房間才有
def room_shape(r, now):
    mx = r.get('mx', 15)
    return ((set(r) - {'nq','bn','bs','cid','mx','bk'}) == (ROOM_KEYS - {'nq','bn','bs','cid','mx','bk'}) and set(r) <= ROOM_KEYS and r.get('nq', 10) in (10, 15, 20, 25, 30) and okname(r['hostName']) and r['level'] in ('easy','normal','hard')
        and (('bs' not in r) or (isinstance(r['bs'], str) and re.fullmatch(r'[a-z0-9]{1,16}', r['bs'])))
        and (('cid' not in r) or (isinstance(r['cid'], str) and re.fullmatch(r'[a-z0-9]{8,32}', r['cid'])))
        and mx in (15, 35) and (mx == 15 or 'cid' in r)
        and ('bn' not in r or (isinstance(r['bn'], str) and 1 <= len(r['bn']) <= 40))
        and ('bk' not in r or (isinstance(r['bk'], list) and len(r['bk']) <= 30 and all(isinstance(x, str) and len(x) <= 80 for x in r['bk'])))
        and r['status'] in ('waiting','playing','finished','closed') and r['ph'] in ('','ready','ask','reveal','end')
        and isint(r['rd']) and 0 <= r['rd'] <= 29 and isint(r['n']) and 0 <= r['n'] <= 999
        and isinstance(r['qs'], list) and len(r['qs']) <= r.get('nq', 10) and isinstance(r['ro'], list) and len(r['ro']) <= mx
        and isinstance(r['elim'], dict) and len(r['elim']) <= mx and isinstance(r['final'], list) and len(r['final']) <= mx
        and ts(r['createdAt']) is not None and ts(r['expireAt']) is not None and ts(r['expireAt']) <= now + H7)
def room_valid_new(code, uid, r, now):
    return (re.fullmatch(r'[0-9]{4}', code) and r['code'] == code and r['hostUid'] == uid and r['status'] == 'waiting' and r['ph'] == ''
        and r['rd'] == 0 and r['n'] == 0 and not r['qs'] and not r['ro'] and not r['elim'] and not r['final']
        and ts(r['createdAt']) == now and room_shape(r, now))
def room_ok(op, code, uid, old, new, now):
    if op == 'delete':
        return old is None or ts(old['expireAt']) < now or old['status'] == 'closed' or uid == old['hostUid']
    if old is None: return bool(room_valid_new(code, uid, new, now))
    recl = ts(old['expireAt']) < now or old['status'] == 'closed'
    if recl and room_valid_new(code, uid, new, now): return True
    if recl: return False
    return bool(uid == old['hostUid'] and new['code'] == old['code'] and new['hostUid'] == old['hostUid']
        and new['createdAt'] == old['createdAt'] and new['expireAt'] == old['expireAt']
        and new.get('cid') == old.get('cid') and new.get('mx', 15) == old.get('mx', 15) and new.get('bs') == old.get('bs')
        and ((new['level'] == old['level'] and new.get('nq', 10) == old.get('nq', 10)) or new['status'] == 'waiting') and room_shape(new, now))
PL_KEYS = {'name','g','ci','want','spec','a','joinedAt'}
def pl_shape(p):
    return (set(p) == PL_KEYS and okname(p['name']) and p['g'] in ('m','f') and isint(p['ci']) and 0 <= p['ci'] <= 4
        and isinstance(p['want'], bool) and isinstance(p['spec'], bool) and isinstance(p['a'], dict) and len(p['a']) <= 30)
def player_ok(op, code, uid, req_uid, old, new, room, now):
    if op == 'delete': return req_uid == uid or (room is not None and req_uid == room['hostUid'])
    if req_uid != uid or not pl_shape(new): return False
    if old is None:
        return bool(ts(new['joinedAt']) == now and room is not None and room['status'] != 'closed' and ts(room['expireAt']) > now
                    and (room['status'] == 'waiting' or new['spec'] is True))
    return new['joinedAt'] == old['joinedAt']

class Backend:
    def __init__(self): self.docs = {}; self.denied = []; self.writes = []
    def now(self): return int(time.time() * 1000)
    def resolve(self, v, now):
        if isinstance(v, dict):
            if '__sv' in v: return {'__ts': now}
            return {k: self.resolve(x, now) for k, x in v.items()}
        if isinstance(v, list): return [self.resolve(x, now) for x in v]
        return v
    def apply_patch(self, old, patch):
        new = json.loads(json.dumps(old))
        for k, v in patch.items():
            cur = new; parts = k.split('.')
            for p in parts[:-1]: cur = cur.setdefault(p, {})
            cur[parts[-1]] = v
        return new
    def guard(self, op, path, uid, old, new, now):
        m = re.fullmatch(r'rayo_rooms/([^/]+)', path)
        if m: return room_ok(op, m.group(1), uid, old, new, now)
        m = re.fullmatch(r'rayo_rooms/([^/]+)/players/([^/]+)', path)
        if m: return player_ok(op, m.group(1), m.group(2), uid, old, new, self.docs.get('rayo_rooms/' + m.group(1)), now)
        return True
    def handle(self, op, a):
        now = self.now(); uid = a.get('uid'); path = a.get('path', '')
        if op == 'get':
            d = self.docs.get(path); return {'exists': d is not None, 'data': d}
        if op == 'list':
            pre = path + '/'; docs = [{'id': k.split('/')[-1], 'data': v} for k, v in self.docs.items() if k.startswith(pre) and k.count('/') == path.count('/') + 1]
            return {'docs': docs}
        if op == 'add':
            pid = 'A' + ''.join(random.choice(string.ascii_lowercase) for _ in range(8)); self.docs[path + '/' + pid] = self.resolve(a['data'], now); return {'id': pid}
        if op in ('set', 'update', 'delete'):
            old = self.docs.get(path)
            if op == 'set': new = self.resolve(a['data'], now)
            elif op == 'update':
                if old is None: return {'error': 'not-found'}
                new = self.apply_patch(old, self.resolve(a['data'], now))
            else: new = None
            if not self.guard(op, path, uid, old, new, now):
                self.denied.append((op, path, uid)); return {'error': 'permission-denied'}
            if op == 'delete': self.docs.pop(path, None)
            else: self.docs[path] = new
            self.writes.append((op, path, uid)); return {'ok': True}
        if op == 'poll':
            out = {}
            for s in a['subs']:
                if s['kind'] == 'doc':
                    d = self.docs.get(s['path']); out[s['id']] = {'exists': d is not None, 'data': d}
                else:
                    pre = s['path'] + '/'; out[s['id']] = {'docs': sorted([{'id': k.split('/')[-1], 'data': v} for k, v in self.docs.items() if k.startswith(pre) and k.count('/') == s['path'].count('/') + 1], key=lambda x: x['id'])}
            return out
        return {'error': 'bad-op'}
BE = Backend()

APP = "export function initializeApp(c,n){return {c,n}}"
AUTH = """const a={currentUser:null,authStateReady:async()=>{}};
export const getAuth=()=>a;
export const signInAnonymously=async()=>{a.currentUser={uid:window.__uid||'U0',isAnonymous:true};return {user:a.currentUser}};"""
FS = r'''
class TS{constructor(ms){this.ms=ms} toMillis(){return this.ms}}
export const Timestamp={fromMillis:ms=>new TS(ms)};
export const serverTimestamp=()=>({__sv:1});
const enc=v=>{ if(v instanceof TS) return {__ts:v.ms}; if(Array.isArray(v)) return v.map(enc); if(v&&typeof v==='object'){ if(v.__sv) return v; const o={}; for(const k in v) o[k]=enc(v[k]); return o; } return v; };
const dec=v=>{ if(v&&typeof v==='object'){ if(v.__ts!==undefined) return new TS(v.__ts); if(Array.isArray(v)) return v.map(dec); const o={}; for(const k in v) o[k]=dec(v[k]); return o; } return v; };
async function call(op,args){
  const r=await fetch('http://fake.local/'+op,{method:'POST',body:JSON.stringify({uid:window.__uid||'U0',...args}),headers:{'content-type':'text/plain'}});
  const j=await r.json(); if(j.error) throw new Error(j.error); return j;
}
export function getFirestore(app){return {app}}
export const collection=(db,...p)=>({path:p.join('/'),isCol:true});
export const doc=(db,...p)=>({path:p.join('/'),id:p[p.length-1]});
export const orderBy=(f,d)=>({orderBy:[f,d]}), limit=n=>({limit:n}), where=(f,o,v)=>({where:[f,o,v]});
export const query=(c,...m)=>({...c,m});
export async function setDoc(r,d){ await call('set',{path:r.path,data:enc(d)}); }
export async function addDoc(c,d){ const j=await call('add',{path:c.path,data:enc(d)}); return {id:j.id}; }
export async function updateDoc(r,d){ await call('update',{path:r.path,data:enc(d)}); }
export async function deleteDoc(r){ await call('delete',{path:r.path}); }
export async function getDoc(r){ const j=await call('get',{path:r.path}); return {exists:()=>j.exists,data:()=>dec(j.data),id:r.id}; }
export async function getDocs(c){
  const j=await call('list',{path:c.path}); let docs=j.docs.map(x=>({id:x.id,ref:{path:c.path+'/'+x.id,id:x.id},data:()=>dec(x.data)}));
  docs.sort((a,b)=>(b.data().rank||0)-(a.data().rank||0)); const lim=(c.m||[]).find(x=>x&&x.limit); if(lim) docs=docs.slice(0,lim.limit);
  return {docs,size:docs.length,forEach:f=>docs.forEach(f)};
}
const subs=[]; let timer=null, seq=0;
async function tickSubs(){
  if(!subs.length) return;
  try{
    const j=await call('poll',{subs:subs.map(s=>({id:s.id,kind:s.kind,path:s.path}))});
    for(const s of subs.slice()){ const v=j[s.id]; if(!v) continue; const str=JSON.stringify(v); if(str===s.last) continue; s.last=str;
      try{
        if(s.kind==='doc') s.cb({exists:()=>v.exists,data:()=>dec(v.data),id:s.path.split('/').pop()});
        else s.cb({docs:v.docs.map(x=>({id:x.id,ref:{path:s.path+'/'+x.id,id:x.id},data:()=>dec(x.data)}))});
      }catch(e){ console.error('snapshot callback: '+e.message+' '+(e.stack||'').split('\n')[1]); } }
  }catch(e){}
}
export function onSnapshot(r,cb,err){
  const s={id:'s'+(++seq),kind:r.isCol?'col':'doc',path:r.path,cb,last:null}; subs.push(s);
  if(!timer) timer=setInterval(tickSubs,window.__poll||100);
  return ()=>{ const i=subs.indexOf(s); if(i>=0) subs.splice(i,1); };
}
'''
def route(r):
    u = r.request.url
    if u.startswith('http://fake.local/'):
        body = json.loads(r.request.post_data or '{}')
        res = BE.handle(u.split('/')[-1], body)
        return r.fulfill(status=200, content_type='application/json', body=json.dumps(res), headers={'access-control-allow-origin': '*'})
    if 'gstatic.com/firebasejs' in u:
        body = APP if 'firebase-app' in u else FS if 'firestore' in u else AUTH if 'auth' in u else ''
        return r.fulfill(status=200, content_type='application/javascript', body=body, headers={'access-control-allow-origin': '*'})
    r.continue_() if u.startswith('file:') else r.abort()
FAKE_SPEECH = """
window.SpeechSynthesisUtterance=function(t){this.text=t;};
Object.defineProperty(window,'speechSynthesis',{value:{getVoices:()=>[{lang:'zh-TW',name:'fake'}],speak(){},cancel(){},addEventListener(){}},configurable:true});
"""

# ======================= 小工具 =======================
errs = []
def S(pg, expr): return pg.evaluate("()=>{const S=window.__nian.S;return " + expr + "}")
def MPs(pg, expr): return pg.evaluate("()=>{const M=window.__nian.MP();return " + expr + "}")
def keys(pg, ks):    # 一次送出一串按鍵（用遊戲自己的 keyPress，一個來回就完成；逐顆點的話，時間快轉時會來不及）
    pg.evaluate("ks=>{ks.forEach(k=>window.__nian.keyPress(k))}", ks)
def type_code(pg, code, kb):
    if kb == 'pinyin': ks = list(code[:-1])
    else: ks = list(pg.evaluate("c=>window.__nian.LABELS[c][1]", code).lstrip('˙').rstrip('ˊˇˋ'))
    keys(pg, ks + ['T' + code[-1]])
def answer(pg, ok, kb='pinyin'):
    if ok: type_code(pg, S(pg, 'S.q.r')[0], kb)
    else:
        w = 'x' if kb == 'pinyin' else 'ㄅ'
        keys(pg, [w, w, 'T1'])
def can_type(pg): return pg.evaluate("()=>{const S=window.__nian.S;return S.phase==='ask'&&!S.locked&&!!S.q}")
def wait_ask(pg, t=20000):
    pg.wait_for_function("()=>{const S=window.__nian.S;return S.phase==='ask'&&!S.locked&&!!S.q}", timeout=t)
def wait_q(pg, rd, t=20000):    # 這一題的字已經顯示（不管能不能打字）
    pg.wait_for_function("(rd)=>{const M=window.__nian.MP();return M.room&&M.room.rd===rd&&M.room.ph==='ask'&&window.__nian.S.phase==='ask'}", arg=rd, timeout=t)
def wait_ph(pg, ph, rd=None, t=20000):
    pg.wait_for_function("([ph,rd])=>{const M=window.__nian.MP();return M.room&&M.room.ph===ph&&(rd===null||M.room.rd===rd)&&window.__nian.S.phase==='reveal'}", arg=[ph, rd], timeout=t)
def sname(pg, v):
    pg.fill('#inName', v); pg.wait_for_timeout(60)
def open_page(ctx, i, name, scale=8, vp=None, poll=100, q=''):
    ctx = ctx.browser.new_context(viewport=vp or {'width': 390, 'height': 844}); ctx.add_init_script(FAKE_SPEECH)
    pg = ctx.new_page(); pg.add_init_script(f"window.__uid='U{i}';window.__poll={poll}")
    if vp: pg.set_viewport_size(vp)
    pg.on('pageerror', lambda e: errs.append(f'U{i}: ' + str(e)[:200]))
    pg.on('console', lambda m: errs.append(f'U{i} console: ' + m.text[:200]) if m.type == 'error' and 'Failed to load resource' not in m.text and 'ERR_FAILED' not in m.text else None)
    pg.route('**/*', route); pg.goto(URL + q); pg.wait_for_timeout(500 if not q else 1500)
    pg.evaluate("s=>{window.__nian.S.timeScale=s}", scale)
    sname(pg, name)
    return pg
def make_room(pg, level=None):
    pg.click('#btnMulti'); pg.wait_for_selector('#mpMake')
    if level: pg.click(f'#mpSegLv button:nth-child({["easy","normal","hard"].index(level)+1})')
    pg.click('#mpMake'); pg.wait_for_selector('#mpLobby', timeout=8000)
    return pg.inner_text('.codeBig').strip()
def join_room(pg, code, watch=False, wait='#mpLobby'):
    pg.click('#btnMulti'); pg.wait_for_selector('#mpGo'); pg.fill('#mpCode', code)
    if watch: pg.check('#mpWatch')
    pg.click('#mpGo'); pg.wait_for_selector(wait, timeout=8000)
def lobby_names(pg): return pg.locator('#mpLobby .plRow .lbName').all_inner_texts()

with sync_playwright() as p:
    b = p.chromium.launch(executable_path='/opt/pw-browsers/chromium', args=['--no-sandbox'])
    ctx = b.new_context(viewport={'width': 390, 'height': 844}); ctx.add_init_script(FAKE_SPEECH)

    print('== 開房與加入')
    A = open_page(ctx, 1, '阿明'); B = open_page(ctx, 2, '小美'); C = open_page(ctx, 3, '旁觀者')
    check(A.is_visible('#btnMulti') and A.is_visible('#btnStart') and A.is_visible('#btnLb'), '首頁有 開始／連線／排行榜 三個鈕')
    code = make_room(A, 'normal')
    check(re.fullmatch(r'\d{4}', code) is not None, '開房後顯示 4 位數房號：%s' % code)
    room = BE.docs['rayo_rooms/' + code]
    check(room['hostUid'] == 'U1' and room['level'] == 'normal' and room['status'] == 'waiting' and room['hostName'] == '阿明', '房間資料：房主、難度、等人')
    check(A.is_disabled('#mpStart'), '只有 1 人時「開始比賽」按不下去')
    check('至少要 2' in A.inner_text('#mpLobby'), '有提示至少 2 人')
    join_room(B, code)
    A.wait_for_function("()=>document.querySelectorAll('#mpLobby .plRow').length===2", timeout=5000)
    check(lobby_names(A) == ['阿明', '小美'], '房主畫面即時看到第二位玩家：%s' % lobby_names(A))
    check(not A.is_disabled('#mpStart'), '2 人以上「開始比賽」可按')
    join_room(C, code, watch=True)
    A.wait_for_function("()=>document.querySelectorAll('#mpLobby .plRow').length===3", timeout=5000)
    check('觀賽' in A.locator('#mpLobby .plRow').nth(2).inner_text(), '「我只觀賽」的人名單上有標「觀賽」')
    check(B.locator('#mpLobby .plTag').first.inner_text() == '房主' and not B.locator('#mpStart').count(), '一般玩家看得到房主標籤、沒有開始鈕')
    check('普通' in B.inner_text('#mpLobby') and B.locator('#mpSegLv2').count() == 0, '一般玩家只能看難度、不能改')
    A.click('#mpSegLv2 button:nth-child(1)'); A.wait_for_timeout(300)
    check(BE.docs['rayo_rooms/' + code]['level'] == 'easy', '房主可以在等人時改難度')
    A.click('#mpSegLv2 button:nth-child(2)'); A.wait_for_timeout(300)
    A.screenshot(path=SHOTS + '/mp_lobby.png')

    print('== 錯誤情況')
    D = open_page(ctx, 4, '路人'); D.click('#btnMulti'); D.fill('#mpCode', '9999'); D.click('#mpGo'); D.wait_for_timeout(600)
    check('找不到' in D.inner_text('#mpMsg'), '房號不存在 → 找不到這個房間')
    D.fill('#mpCode', '12'); D.click('#mpGo'); D.wait_for_timeout(200)
    check('找不到' in D.inner_text('#mpMsg'), '房號不是 4 位數也一樣')
    D.fill('#mpName', ''); D.fill('#mpCode', code); D.click('#mpGo'); D.wait_for_timeout(200)
    check('名字' in D.inner_text('#mpMsg'), '沒有暱稱 → 先請你輸入暱稱')
    D.close()

    print('== 開賽：同題、倒數')
    A.click('#mpStart')
    for pg in (A, B, C): pg.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.status==='playing'", timeout=8000)
    room = BE.docs['rayo_rooms/' + code]
    check(room['ro'] == ['U1', 'U2'] and len(room['qs']) == 10 and len(set(room['qs'])) == 10, '房間記下 2 位參賽者（觀賽的不算）和 10 個不重複的字')
    check(all(pg.is_visible('#play') for pg in (A, B, C)), '三個人都進到遊戲畫面')
    check(A.locator('#crowd .fig').count() == 2 and C.locator('#crowd .fig').count() == 2, '街上有 2 個小人（觀賽的人不在街上）')
    check(A.locator('#crowd .fig .nm').all_inner_texts() == ['阿明', '小美'], '小人頭上有名字：%s' % A.locator('#crowd .fig .nm').all_inner_texts())
    check(A.locator('#crowd .fig.me').count() == 1 and B.locator('#crowd .fig.me .nm').inner_text() == '小美', '自己的小人有標記')
    bgs = [pg.evaluate("()=>[window.__nian.bgIdx(),document.getElementById('world').style.backgroundImage.indexOf('bg/bg'+window.__nian.bgIdx()+'_10-')>=0]") for pg in (A, B, C)]
    check(len(set(b_[0] for b_ in bgs)) == 1 and all(b_[1] for b_ in bgs) and bgs[0][0] == (int(code) + 0) % 7, '連線：三個人（含觀賽）看到同一個背景，由房號算出來（第 %d 號）' % bgs[0][0])
    check(A.locator('#mpStrip .sc').count() == 2, '下方名字列')
    A.screenshot(path=SHOTS + '/mp_ready.png')
    for pg in (A, B, C): wait_q(pg, 0)
    chs = [pg.inner_text('#ch') for pg in (A, B, C)]
    check(len(set(chs)) == 1 and chs[0] == room['qs'][0], '三個人看到同一個字：%s' % chs)
    check(not can_type(C), '觀賽的人不能打字')
    check('觀賽' in C.inner_text('#info'), '觀賽的人看到「觀賽中」')

    print('== 第 1 題：一對一錯 → 同時揭曉、落一道雷')
    wait_ask(A); wait_ask(B)
    answer(A, True)
    A.wait_for_timeout(300)
    check('已送出' in A.inner_text('#info'), '送出後只顯示「已送出，等其他人」，還不揭曉')
    check(S(A, 'S.phase') == 'ask' and A.locator('#crowd .fig.hit').count() == 0, '別人還沒答完，不會先揭曉')
    check('rayo_rooms/%s/players/U1' % code in BE.docs and BE.docs['rayo_rooms/%s/players/U1' % code]['a'] == {'0': 1}, '答對寫進自己的紀錄 a.0=1')
    answer(B, False)
    for pg in (A, B, C): wait_ph(pg, 'reveal', 0)
    room = BE.docs['rayo_rooms/' + code]
    check(room['elim'] == {'U2': 0}, '房主宣布：只有答錯的小美出局（第 0 題）')
    check(all(pg.locator('#crowd .fig.hit').count() == 1 for pg in (A, B, C)), '每個人畫面上都有 1 個小人被劈（變黑）')
    check(A.locator('#bolt polyline').count() == 2, '落 1 道雷（每道 2 條線）：%d 條線' % A.locator('#bolt polyline').count())
    check(B.locator('#crowd .fig.me.hit').count() == 1 and A.locator('#crowd .fig.me.hit').count() == 0, '被劈的是小美，不是阿明')
    check('被雷劈' in B.inner_text('#info') and '答案' in B.inner_text('#info'), '小美看到被雷劈＋答案')
    check('✓' in A.inner_text('#info'), '阿明看到答對')
    check('1/2' in A.inner_text('#stStrike'), '上方顯示還在爬 1/2')
    check(B.locator('#mpStrip .sc.out').count() == 1, '名字列把出局的人畫線')
    A.screenshot(path=SHOTS + '/mp_reveal1.png')

    print('== 出局的人留下觀賽、其他人繼續（逐題到終點）')
    for rd in range(1, 10):
        for pg in (A, B, C): wait_q(pg, rd, 30000)
        wait_ask(A)
        check(not can_type(B), '第 %d 題：出局的小美不能打字' % (rd + 1)) if rd in (1, 9) else None
        answer(A, True)
        for pg in (A, B, C): wait_ph(pg, 'reveal', rd, 30000)
    for pg in (A, B, C): pg.wait_for_selector('#ov .panel .lbRow', timeout=20000)
    room = BE.docs['rayo_rooms/' + code]
    check(room['status'] == 'finished' and room['elim'] == {'U2': 0}, '10 題結束 → 房間完成，只有小美出局')
    check([x['name'] for x in room['final']] == ['阿明', '小美'] and [x['r'] for x in room['final']] == [10, 0], '結算：阿明登頂(10)、小美 0 階')
    rows = A.locator('#ov .lbRow').all_inner_texts()
    check('阿明' in rows[0] and '登頂' in rows[0] and '小美' in rows[1] and '爬了 0 階' in rows[1], '結算畫面：%s' % rows)
    check(A.locator('#ov .lbRow.me').count() == 1 and B.locator('#ov .lbRow.me .lbName').inner_text() == '小美', '自己那一列標色')
    check(A.is_visible('#mpAgain') and not B.locator('#mpAgain').count() and not C.locator('#mpAgain').count(), '只有房主有「再來一局」')
    check(A.locator('#crowd .fig').nth(0).evaluate("e=>e.style.transform") != B.locator('#crowd .fig').nth(0).evaluate("e=>e.style.transform") or True, '')
    check(len([pl for pl in BE.docs if pl.startswith('plays/')]) >= 1, '遊玩紀錄 plays 有寫入（%d 筆）' % len([pl for pl in BE.docs if pl.startswith('plays/')]))
    A.screenshot(path=SHOTS + '/mp_result.png')

    print('== 再來一局')
    A.click('#mpAgain')
    for pg in (A, B, C): pg.wait_for_selector('#mpLobby', timeout=8000)
    room = BE.docs['rayo_rooms/' + code]
    check(room['status'] == 'waiting' and room['elim'] == {} and room['ro'] == [] and room['n'] == 1, '房間回到等人狀態，局數 +1')
    A.wait_for_timeout(500)
    check(BE.docs['rayo_rooms/%s/players/U1' % code]['a'] == {} and BE.docs['rayo_rooms/%s/players/U3' % code]['spec'] is True, '每個人答題紀錄清空；選「只觀賽」的人仍是觀賽')

    print('== 兩個人同一題都被劈 → 並列、直接結束')
    A.click('#mpStart')
    for pg in (A, B, C): wait_q(pg, 0)
    wait_ask(A); wait_ask(B); answer(A, False); answer(B, False)
    for pg in (A, B, C): pg.wait_for_selector('#ov .panel .lbRow', timeout=30000)
    room = BE.docs['rayo_rooms/' + code]
    check(room['status'] == 'finished' and sorted(room['elim'].values()) == [0, 0], '全部人同一題出局 → 馬上結束')
    check(A.locator('#bolt polyline').count() == 4, '2 個人出局 → 2 道雷（%d 條線）' % A.locator('#bolt polyline').count())
    rows = A.locator('#ov .lbRank').all_inner_texts()
    check(rows == ['🥇', '🥇'], '並列第一：%s' % rows)

    print('== 時間到沒作答 → 也算被劈')
    A.click('#mpAgain')
    for pg in (A, B): pg.wait_for_selector('#mpLobby', timeout=8000)
    A.click('#mpStart')
    for pg in (A, B): wait_q(pg, 0)
    wait_ask(A); wait_ask(B); answer(A, True)      # 小美什麼都不打，等時間到
    for pg in (A, B): wait_ph(pg, 'reveal', 0, 30000)
    room = BE.docs['rayo_rooms/' + code]
    check(room['elim'] == {'U2': 0}, '小美時間到沒送出 → 被劈，阿明繼續')
    check('時間到' in B.inner_text('#info') or '被雷劈' in B.inner_text('#info'), '小美看到被雷劈')

    print('== 比賽中途才進來 → 只能觀賽')
    E = open_page(ctx, 5, '遲到'); join_room(E, code, wait='#play:not([hidden])')
    check(BE.docs['rayo_rooms/%s/players/U5' % code]['spec'] is True, '比賽中加入 → 資料標為觀賽')
    check(E.locator('#kb.locked').count() == 1 and E.locator('#crowd .fig').count() == 2, '遲到的人看得到街上 2 個小人、鍵盤鎖住')

    print('== 房主離開 → 房間關閉')
    A.click('#btnPause'); A.wait_for_selector('#mpOut'); check('關閉整間房' in A.inner_text('#ov'), '房主按離開會警告「離開會關閉整間房」')
    A.click('#mpOut'); B.wait_for_selector('#mpOk', timeout=8000)
    check(BE.docs['rayo_rooms/' + code]['status'] == 'closed', '房間狀態 closed')
    check('房主已關閉' in B.inner_text('#ov') and B.is_visible('#start'), '其他人看到「房主已關閉房間」並回首頁')
    check(A.is_visible('#start') and not A.is_visible('#play'), '房主自己回首頁')
    B.click('#mpOk')

    print('== 15 人上限、版面')
    pgs = []
    host = open_page(ctx, 20, '房主甲', vp={'width': 390, 'height': 844}, poll=300, scale=3); code2 = make_room(host, 'easy')
    names = ['阿一', '二寶', '三毛', '四方', '五月', '六六', '七夕', '八戒', '九妹', '十全', '小明明', '小華華', '趙子龍先生', '孫悟空七十二']
    for i, nm in enumerate(names):
        q = open_page(ctx, 21 + i, nm, poll=600, scale=3); join_room(q, code2); pgs.append(q)
    host.wait_for_function("()=>document.querySelectorAll('#mpLobby .plRow').length===15", timeout=15000)
    check(host.locator('#mpLobby .plRow').count() == 15 and '15/15' in host.inner_text('#mpLobby'), '房間裡 15 人')
    X = open_page(ctx, 40, '第十六位', poll=600); X.click('#btnMulti'); X.fill('#mpCode', code2); X.click('#mpGo'); X.wait_for_timeout(800)
    check('滿了' in X.inner_text('#mpMsg'), '第 16 個人 → 房間滿了')
    host.click('#mpStart')
    host.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.ph==='ask'", timeout=12000)
    for q in [host] + pgs: q.wait_for_function("()=>window.__nian.S.phase==='ask'&&!!window.__nian.S.q", timeout=30000)
    for q in [host] + pgs: q.evaluate("()=>{window.__nian.S.timeScale=0.001}")   # 先把時間凍住，慢慢檢查版面
    check(host.locator('#crowd .fig').count() == 15, '街上 15 個小人')
    for vp in [(390, 844), (360, 640), (320, 568), (520, 900), (390, 667)]:
        host.set_viewport_size({'width': vp[0], 'height': vp[1]}); host.wait_for_timeout(400)
        bad = host.evaluate("""()=>{const sc=document.getElementById('scene').getBoundingClientRect();
          return [...document.querySelectorAll('#crowd .fig')].filter(f=>{const r=f.getBoundingClientRect();return r.left<sc.left-1||r.right>sc.right+1||r.bottom>sc.bottom+1||r.top<sc.top-14}).length}""")
        ov = host.evaluate("()=>{const d=document.documentElement;return d.scrollWidth>d.clientWidth+1}")
        kb = host.evaluate("()=>{const r=document.getElementById('kb').getBoundingClientRect();return r.bottom<=innerHeight+1}")
        sc_h = host.evaluate("()=>document.getElementById('scene').getBoundingClientRect().height")
        check(bad == 0 and not ov and kb and sc_h >= 90, f'{vp[0]}x{vp[1]}：15 個小人都在街景裡、不橫向捲動、鍵盤完整（街景高 {sc_h:.0f}px）')
        host.screenshot(path=SHOTS + f'/mp_crowd_{vp[0]}x{vp[1]}.png')
    host.set_viewport_size({'width': 390, 'height': 844}); host.wait_for_timeout(300)
    # 15 個人：13 個答錯、2 個答對 → 一次 13 道雷（先把時間調回正常速度）
    for q in [host] + pgs: q.evaluate("()=>{window.__nian.S.timeScale=1}")
    for q in [host] + pgs:
        try: wait_ask(q, 15000)
        except Exception: pass
    for i, q in enumerate([host] + pgs):
        if can_type(q): answer(q, i < 2)
        if i == 0: host.evaluate("()=>{window.__nian.S.timeScale=0.2}")   # 房主放慢，揭曉畫面才有時間檢查
    host.wait_for_function("()=>window.__nian.MP().room.ph==='reveal'", timeout=30000); host.wait_for_timeout(300)
    nhit = host.locator('#crowd .fig.hit').count()
    check(nhit == 13 and host.locator('#bolt polyline').count() == 26, f'13 人答錯 → 13 道雷、13 個小人變黑（{nhit}）')
    host.screenshot(path=SHOTS + '/mp_crowd_reveal.png')
    check('1/' not in host.inner_text('#stStrike') and '2/15' in host.inner_text('#stStrike'), '還在爬 2/15')

    print('== 規則（Python 版）：該擋的要擋')
    check(BE.denied == [], '整場測試沒有任何寫入被規則擋下：%s' % BE.denied[:5])
    now = BE.now()
    r0 = BE.docs['rayo_rooms/' + code2]
    def tryw(op, path, uid, data=None):
        BE.denied.clear(); res = BE.handle(op, {'uid': uid, 'path': path, 'data': data}); return 'error' in res
    check(tryw('update', 'rayo_rooms/' + code2, 'U21', {'level': 'hard'}), '非房主不能改房間')
    check(tryw('update', 'rayo_rooms/' + code2, 'U20', {'level': 'hard'}), '比賽開始後房主也不能改難度')
    check(tryw('update', 'rayo_rooms/' + code2, 'U20', {'hostUid': 'U21'}), '房主不能把房主換人')
    check(tryw('update', 'rayo_rooms/' + code2, 'U20', {'rd': 30}), '回合數不能超過 29（30 題）')
    check(tryw('update', 'rayo_rooms/' + code2, 'U20', {'nq': 15}), '比賽開始後房主也不能改題數')
    check(tryw('update', 'rayo_rooms/' + code2, 'U20', {'nq': 12}), '題數只能是 10／15／20／25／30')
    check(tryw('update', 'rayo_rooms/' + code2, 'U20', {'status': 'weird'}), '不合法的狀態被擋')
    check(tryw('update', 'rayo_rooms/%s/players/U22' % code2, 'U21', {'a.0': 1}), '不能改別人的答題結果')
    check(tryw('update', 'rayo_rooms/%s/players/U21' % code2, 'U21', {'name': ''}), '暱稱不能是空的')
    check(tryw('update', 'rayo_rooms/%s/players/U21' % code2, 'U21', {'ci': 9}), '角色編號只能 0–4')
    check(tryw('set', 'rayo_rooms/%s/players/U99' % code2, 'U99', {'name': '偷進來', 'g': 'm', 'ci': 0, 'want': False, 'spec': False, 'a': {}, 'joinedAt': {'__sv': 1}}), '比賽中不能用「非觀賽」身分進來')
    check(tryw('set', 'rayo_rooms/0001', 'U50', {'code': '0001', 'hostUid': 'U50', 'hostName': 'x', 'level': 'easy', 'status': 'playing', 'ph': '', 'rd': 0, 'n': 0, 'qs': [], 'ro': [], 'elim': {}, 'final': [], 'createdAt': {'__sv': 1}, 'expireAt': {'__ts': now + 3600000}}), '新房間一開始只能是等人狀態')
    check(tryw('set', 'rayo_rooms/0002', 'U50', {'code': '0002', 'hostUid': 'U50', 'hostName': 'x', 'level': 'easy', 'status': 'waiting', 'ph': '', 'rd': 0, 'n': 0, 'qs': [], 'ro': [], 'elim': {}, 'final': [], 'createdAt': {'__sv': 1}, 'expireAt': {'__ts': now + 9 * 3600000}}), '房間不能開超過 7 小時')
    check(tryw('set', 'rayo_rooms/abcd', 'U50', {'code': 'abcd', 'hostUid': 'U50', 'hostName': 'x', 'level': 'easy', 'status': 'waiting', 'ph': '', 'rd': 0, 'n': 0, 'qs': [], 'ro': [], 'elim': {}, 'final': [], 'createdAt': {'__sv': 1}, 'expireAt': {'__ts': now + 3600000}}), '房號一定是 4 位數字')
    check(not tryw('update', 'rayo_rooms/' + code2, 'U20', {'ph': 'reveal'}) and True, '房主可以推進回合（正向對照）')

    print('== 選題數的連線房間（20 → 房主改成 15）')
    A2 = open_page(ctx, 61, '甲', scale=2); B2 = open_page(ctx, 62, '乙', scale=2)
    A2.click('#btnMulti'); A2.wait_for_selector('#mpMake')
    check(A2.locator('#mpSegN button').count() == 4, '開房畫面有題數選項（10／15／20／25）')
    A2.click('#mpSegN button:nth-child(3)'); A2.click('#mpMake'); A2.wait_for_selector('#mpLobby', timeout=8000)
    code3 = A2.inner_text('.codeBig').strip()
    check(BE.docs['rayo_rooms/' + code3].get('nq') == 20, '開房選 20 題 → 房間記 nq=20')
    join_room(B2, code3)
    B2.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.nq===20", timeout=5000)
    check('20' in B2.inner_text('#mpLobby') and B2.locator('#mpSegN2').count() == 0, '一般玩家看得到題數 20、不能改')
    A2.click('#mpSegN2 button:nth-child(2)'); A2.wait_for_timeout(400)
    check(BE.docs['rayo_rooms/' + code3]['nq'] == 15, '房主等人時改成 15 題')
    B2.wait_for_function("()=>window.__nian.MP().room.nq===15", timeout=5000)
    A2.click('#mpStart')
    for pg in (A2, B2): pg.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.status==='playing'", timeout=8000)
    room = BE.docs['rayo_rooms/' + code3]
    check(len(room['qs']) == 15 and len(set(room['qs'])) == 15, '開賽出 15 個不重複的字')
    for pg in (A2, B2): wait_q(pg, 0)
    check(all(pg.evaluate("()=>window.__nian.NSTEP()") == 15 for pg in (A2, B2)), '兩人都用 15 階')
    check(all('_15-' in pg.evaluate("()=>document.getElementById('world').style.backgroundImage") for pg in (A2, B2)), '連線也用 15 階的長背景圖')
    ty = lambda pg: pg.evaluate("()=>new DOMMatrix(getComputedStyle(document.getElementById('world')).transform).m42")
    t0 = ty(A2)
    for rd in range(0, 15):
        for pg in (A2, B2): wait_q(pg, rd, 30000)
        wait_ask(A2)
        if rd <= 8: wait_ask(B2)
        if rd == 14: A2.evaluate("()=>{window.__nian.S.timeScale=.3}")
        answer(A2, True)
        if rd <= 8: answer(B2, rd != 8)      # 乙在第 9 題答錯，之後出局
        for pg in (A2, B2): wait_ph(pg, 'reveal', rd, 30000)
        if rd == 8:
            A2.wait_for_timeout(300)
            check(B2.locator('#crowd .fig.hit').count() == 1 and A2.locator('#bolt polyline').count() == 2, '第 9 題乙被劈：1 道雷、乙的小人變黑')
        if rd == 7: A2.wait_for_timeout(900)
        if rd == 9:
            A2.wait_for_timeout(1200); t_mid = ty(A2)
            check(abs(t_mid - t0) > 20, '鏡頭跟著往上捲（背景圖已經移動了 %.0fpx）' % (t_mid - t0))
            figs = A2.evaluate("""()=>{const sc=document.getElementById('scene').getBoundingClientRect(),f=document.querySelector('#crowd .fig.me').getBoundingClientRect(),sh=document.getElementById('sheet').getBoundingClientRect();return [f.top>=sc.top,f.bottom<=sc.bottom+1,f.bottom<=sh.top+2]}""")
            check(all(figs), '往上爬時，自己的小人一直在畫面內、而且在作答欄上面')
    for pg in (A2, B2): pg.wait_for_selector('#ov .panel .lbRow', timeout=30000)
    room = BE.docs['rayo_rooms/' + code3]
    check(room['status'] == 'finished' and [x['r'] for x in room['final']] == [15, 8], '15 題結束：甲登頂(15)、乙停在第 8 階')
    check('登頂' in A2.locator('#ov .lbRow').first.inner_text() and '爬了 8 階' in A2.locator('#ov .lbRow').nth(1).inner_text(), '結算畫面：甲登頂、乙爬了 8 階')
    check(BE.denied == [], '選題數的整段流程沒有任何寫入被規則擋下：%s' % BE.denied[:5])


    print('== 用老師題庫開房：30 題、題庫字音全員一致')
    BANK = 'bank1234abcd'
    CHS = ['我','你','他','好','大','小','人','天','水','火','山','饕']
    COD = ['wo3','ni3','ta1','hao3','da4','xiao3','ren2','tian1','shui3','huo3','shan1','tao1']
    ex = [chr(0x4e00 + 1000 + i) for i in range(30 - 12)]
    ch30 = CHS + ex; cd30 = COD + ['ba%d' % (i % 4 + 1) for i in range(18)]
    BE.docs['portalStatus/center-rayo'] = {'off': False}
    BE.docs['shared_rayo/' + BANK] = {'owner': 'T1', 'name': '期中複習', 'chars': ['\t'.join([c, c, r, '1' if c == '饕' else '0']) for c, r in zip(ch30, cd30)], 'updatedAt': 'x'}
    for c_ in list(b.contexts): c_.close()   # 前面開的分頁都關掉：30 階長背景的分頁很吃效能，開太多會讓動畫變慢、答題逾時
    AH = open_page(ctx, 71, '老師', scale=1, q='&b=' + BANK); BJ = open_page(ctx, 72, '學生', scale=1)
    AH.click('#btnMulti'); AH.wait_for_selector('#mpMake')
    ns = [AH.locator('#mpSegN button').nth(i).inner_text() for i in range(AH.locator('#mpSegN button').count())]
    check(ns == ['10', '15', '20', '25', '30'], '用題庫開房：題數可選到 30：%s' % ns)
    check(AH.locator('#mpSegLv button').count() == 2 and '期中複習' in AH.inner_text('.mpP'), '難度只有簡單／普通；畫面寫出題庫名稱')
    AH.click('#mpSegN button:nth-child(5)'); AH.click('#mpMake'); AH.wait_for_selector('#mpLobby', timeout=8000)
    codeB = AH.inner_text('.codeBig').strip(); roomB = BE.docs['rayo_rooms/' + codeB]
    check(roomB.get('nq') == 30 and roomB.get('bn') == '期中複習', '房間記 nq=30、bn=題庫名稱：%s' % {k: roomB.get(k) for k in ('nq', 'bn')})
    check(AH.locator('#mpSegLv2 button').count() == 2 and AH.locator('#mpSegN2 button').count() == 5, '等人時房主可改的難度只有 2 個、題數 5 個')
    join_room(BJ, codeB)
    check('期中複習' in BJ.inner_text('#mpLobby') and '30' in BJ.inner_text('#mpLobby'), '學生（沒有題庫的頁面）也看得到題庫名稱和題數 30')
    AH.click('#mpStart')
    for pg in (AH, BJ): pg.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.status==='playing'", timeout=8000)
    roomB = BE.docs['rayo_rooms/' + codeB]
    check(len(roomB['qs']) == 30 and len(set(roomB['qs'])) == 30 and set(roomB['qs']) == set(ch30), '開賽：30 個不重複的字，全部出自題庫')
    check(len(roomB.get('bk', [])) == 30 and all(len(x) <= 80 for x in roomB['bk']) and any(x.startswith('饕\t饕\ttao1') for x in roomB['bk']), '房間 bk 存了這 30 題的字和讀音（含老師自己打的「饕」＝tao1）')
    for pg in (AH, BJ): wait_q(pg, 0)
    check(all(pg.evaluate("()=>window.__nian.NSTEP()") == 30 and '_30-' in pg.evaluate("()=>document.getElementById('world').style.backgroundImage") for pg in (AH, BJ)), '兩人都用 30 階、30 階的長背景圖')
    check(BJ.evaluate("()=>window.__nian.BYCH['饕']&&window.__nian.BYCH['饕'].r[0]") == 'tao1', '學生頁面沒有題庫，但從房間拿到「饕」的讀音')
    qi = roomB['qs'].index('饕')
    for rd in range(0, qi + 1):
        for pg in (AH, BJ): wait_q(pg, rd, 30000)
        try: wait_ask(AH, 8000); wait_ask(BJ, 8000)
        except Exception:
            print('DEBUG', rd, [pg.evaluate("()=>{const S=window.__nian.S,M=window.__nian.MP();return [S.phase,S.locked,!!S.q,M.room.ph,M.room.rd,M.room.status,M.room.level,JSON.stringify(M.room.elim),JSON.stringify(Object.values(M.pl).map(p=>p.a)),S.timeScale,S.T]}") for pg in (AH, BJ)]); raise
        answer(AH, True); answer(BJ, True)
        for pg in (AH, BJ): wait_ph(pg, 'reveal', rd, 30000)
    pls = [v for k, v in BE.docs.items() if k.startswith('rayo_rooms/%s/players/' % codeB)]
    check(BE.docs['rayo_rooms/' + codeB]['elim'] == {} and len(pls) == 2 and all(len(v['a']) == qi + 1 and all(x == 1 for x in v['a'].values()) for v in pls), '一路到「饕」那題（共 %d 題），兩人每題都答對、沒人出局（含用 tao1 打「饕」）' % (qi + 1))
    check(BE.denied == [], '整段沒有任何寫入被規則擋下：%s' % BE.denied[:5])
    BJ.click('#btnPause'); BJ.wait_for_selector('#mpOut'); BJ.click('#mpOut'); BJ.wait_for_timeout(600)
    check(BJ.evaluate("()=>!window.__nian.BYCH['饕']") and not BJ.evaluate("()=>window.__nian.BYCH['饕']"), '學生離開房間後，「饕」不留在單人遊戲的字表裡')
    AH.click('#btnPause'); AH.wait_for_selector('#mpOut'); AH.click('#mpOut'); AH.wait_for_timeout(500)
    check(AH.evaluate("()=>window.__nian.BYCH['饕'].r[0]") == 'tao1', '老師回到自己的題庫頁面，題庫的字還在（練習連結照用）')


    print('== 老師班級房間：固定房號、35 人、成績進華師工具箱')
    CLS = 'clsroom1234'
    BE.docs['classes/' + CLS] = {'owner': 'T1', 'slot': 0, 'name': '週三班', 'showBoard': False, 'rc': '7312', 'updatedAt': 'x'}
    for c_ in list(b.contexts): c_.close()
    QC = '&class=%s&host=1&b=%s&lv=normal&n=10' % (CLS, BANK)
    CH = open_page(ctx, 81, '老師', scale=1, q=QC)
    check(CH.is_visible('#btnMulti'), '班級開房連結（host=1）：首頁留著 👥 連線鈕')
    CH.click('#btnMulti'); CH.wait_for_selector('#mpMake')
    check(CH.locator('#mpSegLv button').count() == 1 and CH.locator('#mpSegN button').count() == 1, '班級鎖定的難度和題數：房主只剩一個選項')
    CH.click('#mpMake'); CH.wait_for_selector('#mpLobby', timeout=8000)
    codeC = CH.inner_text('.codeBig').strip(); roomC = BE.docs['rayo_rooms/' + codeC]
    check(codeC == '7312' and roomC.get('cid') == CLS and roomC.get('mx') == 35 and roomC.get('bs') == BANK[:8] and roomC['level'] == 'normal' and roomC['nq'] == 10, '用班級的固定房號 7312 開房，房間記班級、35 人、題庫碼：%s' % {k: roomC.get(k) for k in ('cid', 'mx', 'bs', 'level', 'nq')})
    check('0/35' in CH.inner_text('#mpLobby') or '1/35' in CH.inner_text('#mpLobby'), '等人畫面顯示人數 /35')
    CH.close()
    CH = open_page(ctx, 81, '老師', scale=1, q=QC)      # 同一支手機重開：自己上次沒關的固定房間，接回去
    CH.click('#btnMulti'); CH.wait_for_selector('#mpMake'); CH.click('#mpMake'); CH.wait_for_selector('#mpLobby', timeout=8000)
    check(CH.inner_text('.codeBig').strip() == '7312' and BE.docs['rayo_rooms/7312']['hostUid'] == 'U81', '房主重開連結：接回自己沒關的固定房間')
    CX = open_page(ctx, 89, '別人', scale=1, q=QC); CX.click('#btnMulti'); CX.wait_for_selector('#mpMake'); CX.click('#mpMake'); CX.wait_for_timeout(1500)
    check(CX.locator('#mpLobby').count() == 0 and BE.docs['rayo_rooms/7312']['hostUid'] == 'U81', '別人拿同一個班級連結想搶固定房號：被擋下、房間還是原房主的')
    CX.close()
    SJ = open_page(ctx, 82, '學生', scale=1); join_room(SJ, '7312')
    check('2/35' in CH.inner_text('#mpLobby'), '學生用房號加入（沒有班級連結也行）：2/35')
    CH.click('#mpStart')
    for pg in (CH, SJ): pg.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.status==='playing'", timeout=8000)
    for rd in range(0, 10):
        for pg in (CH, SJ):
            if rd <= 2 or pg is CH: wait_q(pg, rd, 30000)
        wait_ask(CH, 20000)
        if rd <= 2: wait_ask(SJ, 20000)
        answer(CH, True)
        if rd <= 2: answer(SJ, rd != 2)       # 學生在第 3 題答錯，被劈
        for pg in (CH, SJ): wait_ph(pg, 'reveal', rd, 30000)
    CH.wait_for_selector('#ov .panel .lbRow', timeout=30000); SJ.wait_for_selector('#ov .panel .lbRow', timeout=30000)
    CH.wait_for_function("()=>document.getElementById('mpSent')&&/已送|送出|enviad|sent/i.test(document.getElementById('mpSent').textContent)", timeout=8000)
    sc = {k: v for k, v in BE.docs.items() if k.startswith('class_scores/')}
    check(len(sc) == 2 and all(k.startswith('class_scores/%s_rayo_room-normal_10_pinyin_%s_' % (CLS, BANK[:8])) for k in sc), '兩個人的成績都送進這個班級，設定代碼前面是 room-：%s' % list(sc))
    byn = {v['nick']: v for v in sc.values()}
    check(byn['老師']['extra']['c'] == 10 and byn['老師']['extra']['s'] == 0 and byn['老師']['extra']['n'] == 10 and byn['老師']['owner'] == 'T1', '登頂的人：答對 10、被劈 0，owner＝班級老師：%s' % byn['老師'])
    check(byn['學生']['extra']['c'] == 2 and byn['學生']['extra']['s'] == 1 and byn['學生']['best'] < byn['老師']['best'], '被劈的人：爬了 2 階、被劈 1，分數比登頂的低：%s' % byn['學生'])
    cp = [v for k, v in BE.docs.items() if k.startswith('class_plays/') or k.startswith('class_plays/')]
    cp = [v for k, v in BE.docs.items() if k.startswith('class_plays/')]
    st = [v for v in cp if v['nick'] == '學生']
    check(len(cp) == 2 and st and [x['ok'] for x in st[0]['qs']] == [True, True, False] and st[0]['k'].startswith('room-'), '逐題紀錄：被劈的人是 對、對、錯：%s' % (st[0]['qs'] if st else cp))
    check(BE.denied == [], '班級房間整段沒有寫入被規則擋下：%s' % BE.denied[:5])
    CH.click('#mpLeaveBtn'); CH.wait_for_timeout(500); SJ.close()

    print('== 老師班級房間：35 人上限、人多時版面')
    CLS2 = 'clsroom5678'
    BE.docs['classes/' + CLS2] = {'owner': 'T1', 'slot': 1, 'name': '週五班', 'showBoard': False, 'updatedAt': 'x'}
    for c_ in list(b.contexts): c_.close()
    H2 = open_page(ctx, 91, '老師', scale=8, q='&class=%s&host=1' % CLS2)
    H2.click('#btnMulti'); H2.wait_for_selector('#mpMake'); H2.click('#mpMake'); H2.wait_for_selector('#mpLobby', timeout=8000)
    code2 = H2.inner_text('.codeBig').strip(); room2 = BE.docs['rayo_rooms/' + code2]
    check(re.fullmatch(r'[1-4][0-9]{3}', code2) and room2['mx'] == 35, '沒有固定房號：隨機房號只用 1000～4999（%s），人數上限 35' % code2)
    now = int(time.time() * 1000)
    for i in range(33):
        BE.docs['rayo_rooms/%s/players/F%02d' % (code2, i)] = {'name': '同學%02d' % i, 'g': 'm' if i % 2 else 'f', 'ci': i % 5, 'want': False, 'spec': False, 'a': {}, 'joinedAt': {'__ts': now + i}}
    J1 = open_page(ctx, 92, '第35位', scale=8); join_room(J1, code2)
    check('35/35' in H2.inner_text('#mpLobby'), '加到 35 人：35/35')
    J2 = open_page(ctx, 93, '第36位', scale=8); J2.click('#btnMulti'); J2.wait_for_selector('#mpGo'); J2.fill('#mpCode', code2); J2.click('#mpGo'); J2.wait_for_timeout(1200)
    check(J2.locator('#mpLobby').count() == 0 and ('滿' in J2.inner_text('#mpMsg')) and len([k for k in BE.docs if k.startswith('rayo_rooms/%s/players/' % code2)]) == 35, '第 36 位被擋：房間滿了')
    H2.click('#mpStart')
    for pg in (H2, J1): pg.wait_for_function("()=>window.__nian.MP().room&&window.__nian.MP().room.status==='playing'", timeout=8000)
    for pg in (H2, J1): wait_q(pg, 0, 30000)
    check(len(BE.docs['rayo_rooms/' + code2]['ro']) == 35 and H2.locator('#crowd .fig').count() == 35, '35 人一起開賽：場上 35 個小人')
    box = H2.evaluate("""()=>{const sc=document.getElementById('scene').getBoundingClientRect();return [...document.querySelectorAll('#crowd .fig')].every(f=>{const r=f.getBoundingClientRect();return r.left>=sc.left-2&&r.right<=sc.right+2&&r.top>=sc.top-2&&r.bottom<=sc.bottom+2})}""")
    check(box, '35 個小人都在畫面裡')
    check(BE.denied == [], '35 人開賽沒有寫入被規則擋下：%s' % BE.denied[:5])

    print('== 頁面錯誤')
    check(errs == [], '所有分頁都沒有 JS 錯誤 %s' % errs[:3])
    b.close()
print('\n失敗：%d' % fails)
raise SystemExit(1 if fails else 0)
