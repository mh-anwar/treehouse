"""The page a person watches a private screen in and takes it over (served by lib/sbscreenview.py). One file, nothing from
elsewhere: its policy lets it load nothing and talk only to where it came from. Works with a mouse and with touch."""

import base64
import hashlib

STYLE = """
:root{--bg:#0e1014;--panel:#15181d;--line:#262b32;--fg:#e6e8eb;--dim:#9aa3ae;--acc:#1f5bd1;color-scheme:dark}
@media(prefers-color-scheme:light){:root{--bg:#e9ebee;--panel:#fff;--line:#d9dde2;--fg:#17191d;--dim:#59616d;color-scheme:light}}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{display:flex;flex-direction:column;background:var(--bg);color:var(--fg);overflow:hidden;
font:15px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;touch-action:none}
header,footer{display:flex;align-items:center;gap:8px;padding:8px 10px;background:var(--panel);border-bottom:1px solid var(--line)}
footer button{flex:none}footer{border:0;border-top:1px solid var(--line);gap:6px;overflow-x:auto;touch-action:pan-x}
#say{flex:1;min-width:0}
button{font:inherit;color:var(--fg);background:transparent;border:1px solid var(--line);border-radius:8px;padding:8px 12px;
min-height:40px;min-width:40px;white-space:nowrap;cursor:pointer;touch-action:manipulation}
button.main,button[aria-pressed=true]{background:var(--acc);border-color:var(--acc);color:#fff}
button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
main{flex:1;position:relative;overflow:hidden;min-height:0}
canvas{position:absolute;left:0;top:0;transform-origin:0 0;touch-action:none}
canvas.mine{cursor:default;outline:2px solid var(--acc)}
#note{position:absolute;inset:0;display:flex;flex-direction:column;gap:14px;align-items:center;justify-content:center;
text-align:center;padding:24px;background:var(--bg)}
#note p{margin:0;max-width:420px}
#type{position:relative;flex:none;border:1px solid var(--line);border-radius:8px;padding:8px 12px;min-height:40px}
#type.main{background:var(--acc);border-color:var(--acc);color:#fff}
#kb{position:absolute;inset:0;width:100%;height:100%;opacity:0;border:0;padding:0;font-size:16px;resize:none}
[hidden]{display:none!important}
"""

BODY = """
<header><span id="say" role="status">Connecting</span><button id="zoomout" aria-label="Smaller">-</button>
<button id="zoomin" aria-label="Larger">+</button><button id="take" class="main" hidden>Take over</button></header>
<main id="room"><canvas id="pic" width="1" height="1"></canvas>
<div id="note"><p id="why">Connecting to the screen.</p><button id="again" class="main" hidden>Keep watching</button></div></main>
<footer id="keys" hidden><label id="type">Keyboard<textarea id="kb" rows="1" aria-label="Typing goes to the screen" autocapitalize="off"
autocomplete="off" autocorrect="off" spellcheck="false"></textarea></label><button data-key="65307">Esc</button><button data-key="65289">Tab</button>
<button data-hold="65507" aria-pressed="false">Ctrl</button><button data-hold="65513" aria-pressed="false">Alt</button>
<button data-hold="65505" aria-pressed="false">Shift</button><button data-key="65293">Enter</button>
<button data-key="65361">Left</button><button data-key="65362">Up</button><button data-key="65364">Down</button>
<button data-key="65363">Right</button></footer>
"""

SCRIPT = """
'use strict';
const $=id=>document.getElementById(id), pic=$('pic'), g=pic.getContext('2d',{alpha:false}), room=$('room'), kb=$('kb');
let ws=null, W=1, H=1, mine=false, zoom=1, px=0, py=0, tries=0, live=false, owed=false, last=0, touched=Date.now(), over=false;
const store='treehouse-screen';
function note(text,again){$('why').textContent=text;$('note').hidden=!text;$('again').hidden=!again}
function send(m){if(ws&&ws.readyState===1)ws.send(JSON.stringify(m))}

// ---------- getting in ----------
async function start(){
  const m=/[#&]k=([\\w-]+)/.exec(location.hash);
  if(m){
    history.replaceState(null,'',location.pathname+location.search);
    const r=await fetch('key',{method:'POST',body:m[1]}).catch(()=>null);
    if(r&&r.ok)sessionStorage.setItem(store,await r.text());
  }
  if(!sessionStorage.getItem(store)){say('Not connected');over=true;
    return note('This link was already used, or it is too old. Ask your agent for a new one.')}
  connect();
}
function connect(){
  const u=new URL('live',location.href);u.protocol=u.protocol.replace('http','ws');u.hash='';
  ws=new WebSocket(u);ws.binaryType='arraybuffer';
  ws.onopen=()=>send({token:sessionStorage.getItem(store)});
  ws.onmessage=e=>typeof e.data==='string'?told(JSON.parse(e.data)):draw(e.data);
  ws.onclose=()=>{live=false;letGo();control('');if(over)return;
    if(++tries>5){say('Not connected');over=true;return note('The screen has closed.')}
    say('Connecting again');setTimeout(connect,400*tries)};
}
function told(m){
  if(m.t==='denied'){over=true;sessionStorage.removeItem(store);say('Not connected');
    return note('This page may not see the screen any more. Ask your agent for a new link.')}
  if(m.t==='hello'){tries=0;live=true;size(m.w,m.h);note('');next(true)}
  if(m.t==='state')control(m.control);
}
function say(t){$('say').textContent=t}
function control(who){
  mine=who==='you';pic.classList.toggle('mine',mine);$('keys').hidden=!mine;
  $('take').hidden=!who;$('take').textContent=mine?'Give back':'Take over';
  if(who)say(mine?'You have the screen. Your agent waits, and can still see it.':who==='someone'?'Someone else has the screen.':'You are watching your agent.');
  if(!mine)kb.blur();
  place();
}
$('take').onclick=()=>{touched=Date.now();letGo();send({t:mine?'give':'take'})};

// ---------- the picture ----------
function size(w,h){W=w;H=h;pic.width=w;pic.height=h;place()}
function draw(buf){
  const d=new DataView(buf);let o=0;
  while(o<buf.byteLength){
    const k=d.getUint8(o),x=d.getUint16(o+1),y=d.getUint16(o+3),w=d.getUint16(o+5),h=d.getUint16(o+7);o+=9;
    if(k===2)size(w,h);
    else if(k===1){g.drawImage(pic,d.getUint16(o),d.getUint16(o+2),w,h,x,y,w,h);o+=4}
    else if(w&&h){const a=new Uint8ClampedArray(buf,o,w*h*4);for(let i=3;i<a.length;i+=4)a[i]=255;g.putImageData(new ImageData(a,w,h),x,y);o+=w*h*4}
  }
  next();
}
// the next picture is asked for only when this one is drawn, by a page somebody can see and still uses
function next(all){
  owed=true;const wait=Math.max(0,(mine?33:100)-(performance.now()-last));
  setTimeout(()=>requestAnimationFrame(()=>{
    if(!owed||!live||document.hidden)return;
    if(!mine&&Date.now()-touched>600000)return note('Paused, because nobody used this page for 10 minutes.',true);
    owed=false;last=performance.now();send({t:'next',all:!!all})}),wait);
}
document.addEventListener('visibilitychange',()=>{if(document.hidden)letGo();else if(owed)next()});
$('again').onclick=()=>{touched=Date.now();note('');next(true)};
for(const n of['pointerdown','pointermove','keydown','wheel'])addEventListener(n,()=>touched=Date.now(),{passive:true,capture:true});

function fit(){return Math.min(room.clientWidth/W,room.clientHeight/H,1.5)}
function place(){
  const s=fit()*zoom,w=W*s,h=H*s,rw=room.clientWidth,rh=room.clientHeight;
  px=w<=rw?(rw-w)/2:Math.min(0,Math.max(rw-w,px));py=h<=rh?(rh-h)/2:Math.min(0,Math.max(rh-h,py));
  pic.style.transform=`translate(${px}px,${py}px) scale(${s})`;
}
function zoomTo(z,cx,cy){
  const a=fit()*zoom;zoom=Math.min(8,Math.max(1,z));const b=fit()*zoom;
  px=cx-(cx-px)*b/a;py=cy-(cy-py)*b/a;place();
}
new ResizeObserver(place).observe(room);
$('zoomin').onclick=()=>zoomTo(zoom*1.5,room.clientWidth/2,room.clientHeight/2);
$('zoomout').onclick=()=>zoomTo(zoom/1.5,room.clientWidth/2,room.clientHeight/2);

// ---------- mouse and touch ----------
function spot(e){const r=pic.getBoundingClientRect();
  return{x:Math.min(W-1,Math.max(0,Math.floor((e.clientX-r.left)*W/r.width))),y:Math.min(H-1,Math.max(0,Math.floor((e.clientY-r.top)*H/r.height)))}}
let btn=0,moved=null,here={x:0,y:0};
function mouse(p,b){btn=b;here=p;moved=null;send({t:'mouse',x:p.x,y:p.y,b})}
function drift(p){here=p;if(!moved)requestAnimationFrame(()=>{if(moved){send({t:'mouse',x:moved.x,y:moved.y,b:btn});moved=null}});moved=p}
function wheel(p,n){for(let i=0;i<Math.min(20,Math.abs(n));i++){send({t:'mouse',x:p.x,y:p.y,b:btn|(n>0?16:8)});send({t:'mouse',x:p.x,y:p.y,b:btn})}}
const bit=[1,2,4];
const fingers=new Map();let one=null,two=null,roll=0;
pic.addEventListener('contextmenu',e=>e.preventDefault());
room.addEventListener('pointerdown',e=>{
  if(e.target!==pic&&e.target!==room)return;
  if(e.pointerType!=='touch'){if(!mine||e.target!==pic)return;e.preventDefault();pic.setPointerCapture(e.pointerId);kb.focus();return mouse(spot(e),btn|(bit[e.button]||0))}
  e.preventDefault();room.setPointerCapture(e.pointerId);fingers.set(e.pointerId,e);
  if(fingers.size===1){one={x:e.clientX,y:e.clientY,e,how:'',at:spot(e)};
    one.timer=setTimeout(()=>{if(one&&!one.how){one.how='held';if(mine&&navigator.vibrate)navigator.vibrate(15)}},450)}
  else{if(one){clearTimeout(one.timer);if(one.how==='drag'&&mine)mouse(spot(one.e),0)}one=null;two=pair()}
});
function pair(){const[a,b]=[...fingers.values()];return{d:Math.hypot(a.clientX-b.clientX,a.clientY-b.clientY)||1,x:(a.clientX+b.clientX)/2,y:(a.clientY+b.clientY)/2}}
room.addEventListener('pointermove',e=>{
  if(e.pointerType!=='touch'){if(mine&&(e.target===pic||btn))drift(spot(e));return}
  if(!fingers.has(e.pointerId))return;
  fingers.set(e.pointerId,e);
  if(two&&fingers.size>1){const n=pair(),r=room.getBoundingClientRect();px+=n.x-two.x;py+=n.y-two.y;zoomTo(zoom*n.d/two.d,n.x-r.left,n.y-r.top);two=n;return}
  if(!one)return;
  const far=Math.hypot(e.clientX-one.x,e.clientY-one.y);
  if(!one.how&&far>10){clearTimeout(one.timer);one.how='swipe'}
  // held first, then moved: a drag with the button down. A swipe scrolls, and moves the picture where it is enlarged
  if(one.how==='held'&&far>6){one.how='drag';if(mine)mouse(one.at,1)}
  if(one.how==='drag'&&mine)drift(spot(e));
  if(one.how==='swipe'){const dx=e.clientX-one.e.clientX,dy=e.clientY-one.e.clientY;
    if(zoom>1||!mine){px+=dx;py+=dy;place()}
    else{roll-=dy;const n=Math.trunc(roll/24);if(n){roll-=n*24;wheel(one.at,n)}}}
  one.e=e;
});
function up(e){
  if(e.pointerType!=='touch'){if(mine&&btn)mouse(spot(e),btn&~(bit[e.button]||0));return}
  if(!fingers.delete(e.pointerId))return;
  if(one){clearTimeout(one.timer);
    if(mine&&e.type==='pointerup'){
      if(!one.how){mouse(one.at,0);mouse(one.at,1);mouse(one.at,0)}
      else if(one.how==='held'){mouse(one.at,0);mouse(one.at,4);mouse(one.at,0)}}
    if(mine&&one.how==='drag')mouse(spot(e),0);
    one=null;roll=0}
  if(fingers.size<2)two=null;
}
room.addEventListener('pointerup',up);room.addEventListener('pointercancel',up);
let turn=0;
room.addEventListener('wheel',e=>{e.preventDefault();
  if(!mine){if(e.ctrlKey){const r=room.getBoundingClientRect();zoomTo(zoom*Math.exp(-e.deltaY/200),e.clientX-r.left,e.clientY-r.top)}else{px-=e.deltaX;py-=e.deltaY;place()}return}
  turn+=e.deltaMode===1?e.deltaY*40:e.deltaY;const n=Math.trunc(turn/53);if(n){turn-=n*53;wheel(spot(e),n)}},{passive:false});

// ---------- keys ----------
const NAMES={Backspace:65288,Tab:65289,Enter:65293,Escape:65307,Delete:65535,Insert:65379,Home:65360,End:65367,PageUp:65365,PageDown:65366,
ArrowLeft:65361,ArrowUp:65362,ArrowRight:65363,ArrowDown:65364,Shift:65505,Control:65507,Alt:65513,ContextMenu:65383};
for(let n=1;n<25;n++)NAMES['F'+n]=65469+n;
const mac=/Mac|iPhone|iPad/.test(navigator.platform);NAMES.Meta=mac?65507:65515;NAMES.OS=65515;
const down=new Map();
function sym(k){if(NAMES[k])return NAMES[k];if([...k].length!==1)return 0;const n=k.codePointAt(0);return n<256?n:0x1000000+n}
function key(s,d){send({t:'key',s,d})}
function letGo(){for(const s of down.values())key(s,0);down.clear();if(btn&&mine)mouse(here,0);btn=0;holds(true)}
function holds(off){for(const b of document.querySelectorAll('[data-hold][aria-pressed=true]')){key(+b.dataset.hold,0);if(off)b.setAttribute('aria-pressed','false')}}
kb.addEventListener('keydown',e=>{
  if(!mine||e.isComposing||e.keyCode===229||e.key==='Dead'||e.key==='AltGraph')return;
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='v')return;       // the paste below brings the text itself
  const s=sym(e.key);if(!s)return;
  e.preventDefault();
  if(e.getModifierState('AltGraph'))for(const[c,m]of[...down])if(m===65507||m===65513){key(m,0);down.delete(c)}
  down.set(e.code||e.key,s);key(s,1);
});
kb.addEventListener('keyup',e=>{const c=e.code||e.key,s=down.get(c);if(s){key(s,0);down.delete(c);holds(true)}});
kb.addEventListener('blur',()=>letGo());
function text(s){if(!mine||!s)return;for(const m of down.values())key(m,0);down.clear();send({t:'text',s});holds(true)}
kb.addEventListener('paste',e=>{e.preventDefault();const s=e.clipboardData.getData('text/plain');for(let i=0;i<s.length;i+=8000)text(s.slice(i,i+8000))});
// phone keyboards send text, not keys; the space kept in the field gives their backspace something to delete
const reset=()=>{kb.value=' ';kb.setSelectionRange(1,1)};
kb.addEventListener('compositionend',e=>{text(e.data);reset()});
kb.addEventListener('input',e=>{if(e.isComposing)return;
  if(e.inputType.startsWith('delete')){key(65288,1);key(65288,0)}
  else if(e.inputType==='insertLineBreak'||e.inputType==='insertParagraph'){key(65293,1);key(65293,0)}
  else if(e.inputType!=='insertCompositionText')text(e.data);
  reset()});
reset();
for(const b of document.querySelectorAll('#keys button'))b.addEventListener('pointerdown',e=>e.preventDefault());
// the label is a real text field: phones, and T3 when it streams this page to one, open their keyboard only for those
kb.addEventListener('focus',()=>$('type').classList.add('main'));kb.addEventListener('blur',()=>$('type').classList.remove('main'));
for(const b of document.querySelectorAll('[data-key]'))b.onclick=()=>{key(+b.dataset.key,1);key(+b.dataset.key,0);holds(true)};
for(const b of document.querySelectorAll('[data-hold]'))b.onclick=()=>{const on=b.getAttribute('aria-pressed')!=='true';b.setAttribute('aria-pressed',on);key(+b.dataset.hold,on?1:0)};
start();
"""


def _hash(text):
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,"
        "initial-scale=1,maximum-scale=1,interactive-widget=resizes-content\"><title>Screen</title>"
        f"<style>{STYLE}</style></head><body>{BODY}<script>{SCRIPT}</script></body></html>")
POLICY = (f"default-src 'none'; style-src 'sha256-{_hash(STYLE)}'; script-src 'sha256-{_hash(SCRIPT)}'; connect-src 'self'; "
          "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
