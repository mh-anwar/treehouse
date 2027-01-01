"""Styles, scripts and the icon of the website (lib/sharedbox-web): plain text, no logic."""

# treehouse icon, inline so the browser never falls back to /favicon.ico (which the gate proxies to T3)
FAVICON = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%2316a34a'/%3E%3Cpath d='M16 5l8 11h-4l5 7H7l5-7H8z' fill='%23fff'/%3E%3Crect x='14.5' y='23' width='3' height='4' fill='%23fff'/%3E%3C/svg%3E"
CSS = """
:root{--bg:#0e1014;--panel:#15181d;--line:#262b32;--line2:#363c46;--fg:#e6e8eb;--mut:#949ba7;--acc:#6ea8ff;
--pri:#3874e0;--pri-h:#4a82e8;--on-pri:#fff;--ring:rgba(110,168,255,.4);
--ok:#4cc38a;--warn:#e6ad45;--bad:#f07a7a;--inset:#0b0d10;--track:#262b32;--btn2:#1d2128;--btn2-h:#242931;--on-acc:#06121f;
--okb:#24533f;--warnb:#5e4b1f;--badb:#5e2a2a;--c2:#b993f5;--grid:#1e232a;--w:1160px;--r:8px;--h:36px;color-scheme:dark}
@media (prefers-color-scheme:light){:root{--bg:#f6f7f9;--panel:#fff;--line:#e3e6ea;--line2:#cfd4db;--fg:#17191d;--mut:#5d6572;
--acc:#1f5bd1;--pri:#1f5bd1;--pri-h:#1a4fb8;--on-pri:#fff;--ring:rgba(31,91,209,.28);
--ok:#16834f;--warn:#935f00;--bad:#c32f2f;--inset:#f3f4f6;--track:#e8eaee;--btn2:#fff;--btn2-h:#f3f4f6;
--on-acc:#fff;--okb:#a8d9c1;--warnb:#ead39f;--badb:#efbcbc;--c2:#7d44d1;--grid:#eef0f3;color-scheme:light}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,"Noto Sans","Liberation Sans","DejaVu Sans",sans-serif;
-webkit-font-smoothing:antialiased;overflow-wrap:break-word}
/* focus: nothing on mouse click, a calm ring for keyboard users */
:focus{outline:none}:focus-visible{outline:2px solid var(--acc);outline-offset:2px;border-radius:4px}
.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
.skip{position:absolute;left:8px;top:-60px;z-index:2;background:var(--panel);border:1px solid var(--line2);border-radius:6px;padding:6px 12px}.skip:focus{top:8px}
header{display:flex;justify-content:space-between;align-items:center;gap:8px 16px;flex-wrap:wrap;min-height:52px;padding:8px max(16px,calc((100% - var(--w))/2 + 16px));
border-bottom:1px solid var(--line);background:var(--panel)}
.brand{font-weight:600;color:var(--fg);text-decoration:none;display:inline-flex;align-items:center;gap:8px;min-height:36px}.brand .host{font-weight:400;color:var(--mut)}
nav{display:flex;flex-wrap:wrap;gap:0 4px}header nav a{color:var(--mut);text-decoration:none;white-space:nowrap;font-size:14px;padding:6px 10px;border-radius:6px}
header nav a:hover{color:var(--fg);background:var(--btn2-h)}header nav a[aria-current]{color:var(--fg);font-weight:500}
main{max-width:var(--w);margin:0 auto;padding:24px 16px 48px}
h1,h2{font-size:16px;font-weight:600;margin:32px 0 12px;line-height:1.35}h3{font-size:15px;font-weight:600;margin:0 0 8px;line-height:1.4}
p{margin:8px 0;max-width:82ch}a{color:var(--acc);text-decoration:underline;text-decoration-color:color-mix(in srgb,currentColor 40%,transparent);text-underline-offset:2px}
a:hover{text-decoration-color:currentColor}
.mut{color:var(--mut)}.sub{color:var(--mut);font-size:13px}.err{color:var(--bad)}b,strong{font-weight:600}
code,pre,.mono,input.mono,textarea{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace}
code{font-size:.87em;background:var(--inset);border:1px solid var(--line);border-radius:4px;padding:1px 5px;overflow-wrap:anywhere}
pre{font-size:12.5px;line-height:1.5;background:var(--inset);border:1px solid var(--line);border-radius:var(--r);padding:12px;overflow:auto}
pre code{border:0;padding:0;background:none}
.card,.sec,.start{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:20px}
.card{margin:0 0 12px}
.sec{margin:0 0 12px}.sec>h3:first-child,.card>h3:first-child{margin-top:0}
.big{font-size:20px;font-weight:600}
.bar{height:6px;background:var(--track);border-radius:3px;overflow:hidden;margin-top:8px}
.bar>i{display:block;height:100%;background:var(--acc);border-radius:3px}
table{width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}
th,td{padding:10px 12px;text-align:left;border-bottom:1px solid var(--line);vertical-align:middle}
th{font-size:12px;color:var(--mut);font-weight:500;white-space:nowrap}
tr:last-child td{border-bottom:0}td .acts,td form{white-space:nowrap}
td.num{white-space:nowrap}.tw{overflow-x:auto;margin:-8px -12px;-webkit-overflow-scrolling:touch}.tw table{min-width:560px}
.pill{display:inline-block;white-space:nowrap;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:500;border:1px solid var(--line);color:var(--mut);line-height:1.5}
.pill.ok{color:var(--ok);border-color:var(--okb)}.pill.warn{color:var(--warn);border-color:var(--warnb)}.pill.bad{color:var(--bad);border-color:var(--badb)}
.note{display:flex;align-items:center;gap:10px;background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:10px 14px;margin:0 0 12px;font-size:14px}
.note p{margin:0}.note .ic{flex:none;display:grid;place-items:center;width:20px;height:20px;border-radius:50%;line-height:1}
.note.ok{border-color:var(--okb)}.note.ok .ic{background:var(--ok);color:var(--on-acc)}
.note.bad{border-color:var(--badb)}.note.bad .ic{background:var(--bad);color:#fff}
.note.busy .ic{width:16px;height:16px;border:2px solid var(--line2);border-top-color:var(--acc);animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.spin{display:inline-block;width:8px;height:8px;border:2px solid var(--line2);border-top-color:var(--acc);border-radius:50%;animation:spin .8s linear infinite;margin-right:6px;flex:none;vertical-align:-1px}
.prj .k{overflow-wrap:anywhere}.prj .pb{display:block;margin-top:2px}.prj .pb:first-child{margin-top:0}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:24px}.cards .card{margin:0}
.mini{width:100%;min-width:90px}.mini .bar{margin-top:4px}
ul.ev{list-style:none;padding:0;margin:0}ul.ev li{padding:8px 0;border-bottom:1px solid var(--line);font-size:14px}ul.ev li:last-child{border:0}
/* form controls: one height, one border, calm focus */
form label{display:block;margin:16px 0 6px;color:var(--fg);font-size:14px;font-weight:500}
input,textarea,select{width:100%;min-height:var(--h);background:var(--panel);color:var(--fg);border:1px solid var(--line2);border-radius:var(--r);
padding:7px 11px;font:inherit;font-size:15px;line-height:1.4;transition:border-color .12s,box-shadow .12s}
input::placeholder,textarea::placeholder{color:var(--mut);opacity:.8}
input:hover,textarea:hover,select:hover{border-color:color-mix(in srgb,var(--line2) 60%,var(--mut))}
input:focus,textarea:focus,select:focus,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px var(--ring);border-radius:var(--r)}
input[readonly],textarea[readonly]{background:var(--inset)}input:disabled,textarea:disabled,select:disabled{opacity:.55;cursor:not-allowed}
input[type=checkbox],input[type=radio]{width:16px;height:16px;min-height:0;margin:0;padding:0;accent-color:var(--pri);box-shadow:none}
textarea{font-size:12.5px;height:90px;resize:vertical}
/* buttons: primary (filled accent), secondary (outlined), danger (outlined red), link */
button,a.btn,summary.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:var(--h);margin-top:16px;background:var(--pri);color:var(--on-pri);
border:1px solid transparent;border-radius:var(--r);padding:0 16px;font:inherit;font-weight:500;font-size:14px;line-height:1.2;cursor:pointer;
text-decoration:none;white-space:nowrap;transition:background-color .12s,border-color .12s;-webkit-tap-highlight-color:transparent}
button:hover,a.btn:hover,summary.btn:hover{background:var(--pri-h)}button:active,a.btn:active{transform:translateY(.5px)}
button:focus-visible,a.btn:focus-visible,summary.btn:focus-visible{outline:2px solid var(--acc);outline-offset:2px;border-radius:var(--r)}
.box{max-width:var(--w)}.box.me{max-width:none}
.box:not(.me){max-width:560px;margin:24px auto 0;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:24px}
.box:not(.me)>h1:first-child{margin-top:0;font-size:20px}.box:not(.me) h2{font-size:16px}.box:not(.me) ul{padding-left:20px}.box:not(.me) li{margin:4px 0}
.box:not(.me) form button[type=submit]{margin-top:20px}
button.sm,a.btn.sm,summary.btn.sm{margin:0;min-height:32px;padding:0 12px;font-size:13px}
.secondary{background:var(--btn2)!important;color:var(--fg)!important;border-color:var(--line2)!important}
.secondary:hover{background:var(--btn2-h)!important}
.danger{background:var(--btn2)!important;color:var(--bad)!important;border-color:var(--line2)!important}
.danger:hover{border-color:var(--bad)!important}[hidden]{display:none!important}
button.linkbtn{display:inline;min-height:0;background:none!important;color:var(--acc)!important;margin:0;padding:0;border:0;border-radius:0;font:inherit;font-weight:inherit;
text-decoration:underline;text-underline-offset:2px;cursor:pointer;white-space:normal}
button:disabled{opacity:.6;cursor:default}button:disabled:active{transform:none}
button.busy::before{content:"";width:12px;height:12px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:spin .8s linear infinite;flex:none}
.start{margin:0 0 12px;padding:24px}
.start h2{margin:0 0 8px;font-size:20px;line-height:1.3}.start>h3,.start .card h3{margin:0 0 8px;font-size:16px}
.start p,.line{margin:8px 0}.line>.btn,.line>form>button:not(.linkbtn),.line>button{margin-top:8px}
.start .card{border:0;background:none;padding:0;margin:0}.start .note{margin:0 0 12px;background:var(--inset)}
.start textarea.prompt{height:auto;min-height:120px;resize:vertical}.byhand{margin:12px 0 0}.byhand>summary{cursor:pointer;color:var(--mut);font-size:14px;padding:4px 0}
.copyrow{display:flex;gap:8px;align-items:center}.copyrow input{flex:1 1 auto;min-width:0;margin:0}.copyrow button{margin:0;flex:none}
input.mono{font-size:12.5px}
.greet{margin:0 0 16px;color:var(--mut)}
/* the "you" strip */
.you{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:4px 24px}
.stat h4{margin:0 0 2px;font-size:13px;font-weight:500;color:var(--mut)}.stat .v{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap;line-height:1.3}
.stat .v small{font-size:13px;color:var(--mut);font-weight:400}.stat .v.mono,.stat .mono{font-size:17px}.stat .sub{margin-top:4px}
.youx{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;justify-content:space-between;border-top:1px solid var(--line);margin-top:16px;padding-top:16px}
.warnline{font-size:13px;color:var(--warn);margin:12px 0 0}
@media(max-width:620px){.you{grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}}
.dash-h{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;margin:32px 0 12px}
.dash-h h2{margin:0}.seg{display:inline-flex;border:1px solid var(--line2);border-radius:var(--r);overflow:hidden;background:var(--panel)}
.seg a{display:inline-flex;align-items:center;min-height:28px;padding:0 12px;font-size:13px;color:var(--mut);text-decoration:none}
.seg a+a{border-left:1px solid var(--line2)}.seg a:hover{color:var(--fg)}
.seg a.on{background:var(--btn2-h);color:var(--fg);font-weight:500}
/* rows: account settings, admin lists */
.rows{list-style:none;margin:0;padding:0}.rows>li{display:flex;align-items:center;gap:8px 16px;flex-wrap:wrap;padding:14px 0;border-bottom:1px solid var(--line);min-height:64px}
.rows>li:first-child{padding-top:0;min-height:50px}.rows>li:last-child{border:0;padding-bottom:0;min-height:50px}
.rows .k{flex:0 0 128px;font-weight:500;font-size:14px}.rows .d{flex:1 1 240px;min-width:0;font-size:14px}.rows .a{flex:none;margin-left:auto}
.rows .a form{display:inline}
@media(max-width:560px){.rows .k{flex-basis:100%}.rows .a{margin-left:0}.rows>li{min-height:0}}
details.sec{padding:0}details.sec>summary{cursor:pointer;font-weight:600;list-style:none;display:flex;justify-content:space-between;align-items:center;
min-height:56px;padding:0 20px;border-radius:10px}details.sec>summary:hover{background:color-mix(in srgb,var(--btn2-h) 60%,transparent)}
details.sec>summary:focus-visible{outline-offset:-2px;border-radius:10px}
details.sec>:not(summary){margin-left:20px;margin-right:20px}details.sec[open]{padding-bottom:20px}
details.sec>summary::-webkit-details-marker{display:none}
details.sec>summary::after{content:"";flex:none;width:7px;height:7px;border-right:1.5px solid var(--mut);border-bottom:1.5px solid var(--mut);transform:rotate(45deg);margin:0 4px 4px 0;transition:transform .15s}
details.sec[open]>summary::after{transform:rotate(-135deg);margin-bottom:-4px}
details.sec[open]>summary{margin-bottom:4px;border-bottom-left-radius:0;border-bottom-right-radius:0}details.sec h3{margin:20px 20px 4px;font-size:14px}details.sec h3:first-of-type{margin-top:4px}
details.sec>summary .sub{font-weight:400;margin-left:auto;margin-right:16px}
/* admin tabs */
.tabs{display:flex;flex-wrap:nowrap;gap:2px;border-bottom:1px solid var(--line);margin:12px 0 20px;overflow-x:auto;scrollbar-width:none}.tabs::-webkit-scrollbar{display:none}
.tabs a{display:inline-flex;align-items:center;min-height:40px;padding:0 12px;margin-bottom:-1px;color:var(--mut);text-decoration:none;font-size:14px;border-bottom:2px solid transparent;white-space:nowrap}
.tabs a:hover{color:var(--fg)}.tabs a:focus-visible{outline-offset:-2px}
.tabs a.on{color:var(--fg);border-bottom-color:var(--acc);font-weight:500}.tabs a .pill{margin-left:6px;font-size:11px;padding:0 6px}
.tabs+h2{margin-top:0}
.fp{margin:0;font-weight:600;color:var(--fg)}.fm{margin:4px 0 0;color:var(--mut);font-size:14px}.steps{margin:16px 0 8px;padding-left:22px}.steps li{margin:0 0 12px;padding-left:4px}.steps li .btn,.steps li button{margin-top:0}.fg{margin:32px 0 4px;font-size:12px;font-weight:500;text-transform:uppercase;letter-spacing:.05em;color:var(--mut)}.inv{display:flex!important;flex-wrap:wrap;gap:8px;align-items:center;margin:4px 0}.inv input{width:auto;flex:1 1 220px;max-width:300px;margin:0}.inv input.short{flex:1 1 140px;max-width:180px}.inv button{margin:0}.flist{display:grid;gap:0}.frow{display:grid;grid-template-columns:160px 1fr;gap:16px;padding:16px 0;border-top:1px solid var(--line)}.fl{font-weight:500;color:var(--mut);font-size:13px;padding-top:2px}@media(max-width:560px){.frow{grid-template-columns:1fr;gap:4px}}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:12px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px;min-width:0}
.tile h3{margin:0 0 4px;font-size:13px;font-weight:500;color:var(--mut)}
.tile .v{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums}.tile .v small{font-size:13px;color:var(--mut);font-weight:400}
.chart{min-width:0;margin-top:16px}
.chart-h{display:flex;flex-wrap:wrap;gap:4px 8px;align-items:center;margin-bottom:8px;font-size:13px}
.plot{position:relative;height:64px}.plot svg{position:absolute;inset:0;width:100%;height:100%;overflow:visible}
.plot .yl{position:absolute;right:0;transform:translateY(-100%);font-size:11px;color:var(--mut);font-variant-numeric:tabular-nums;
background:var(--panel);padding:0 4px;border-radius:3px;line-height:1.3}.plot .yl.lim{color:var(--warn)}
.xl{display:flex;justify-content:space-between;font-size:11px;color:var(--mut);margin-top:4px}
.ln{fill:none;stroke-width:1.5;vector-effect:non-scaling-stroke;stroke-linejoin:round}
.ln.a{stroke:var(--acc)}.ln.b{stroke:var(--c2)}.ar{stroke:none;opacity:.12}.ar.a{fill:var(--acc)}.ar.b{fill:var(--c2)}
.gl{stroke:var(--grid);stroke-width:1;vector-effect:non-scaling-stroke}
.lim{stroke:var(--warn);stroke-width:1.2;stroke-dasharray:5 4;vector-effect:non-scaling-stroke}
.key{display:inline-block;width:10px;height:3px;border-radius:2px;vertical-align:middle;margin-right:4px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--mut);margin-right:6px;flex:none}
.dot.ok{background:var(--ok)}.dot.bad{background:var(--bad)}.dot.warn{background:var(--warn)}
.srv{display:grid;gap:0}.srv>.item{display:flex;flex-direction:column;gap:4px;padding:16px 0;border-bottom:1px solid var(--line);min-width:0}
.srv>.item:first-child{padding-top:0}.srv>.item:last-child{border:0;padding-bottom:0}.srv .sub{overflow-wrap:anywhere}
.acts{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}.srv>.item[hidden]{display:none}
.srvbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 12px;margin:0 0 16px}
.srvsort{font-size:13px;color:var(--mut)}.srvsort[hidden]{display:none}.srvsort select{width:auto;margin:0 0 0 6px;min-height:30px;padding:2px 8px;font-size:13px}
details.sdet{display:inline-block}details.sdet>summary{list-style:none}details.sdet>summary::-webkit-details-marker{display:none}details.sdet[open]{flex-basis:100%;order:8}
.sdb{display:grid;gap:8px;justify-items:start;margin-top:12px;padding:12px 16px;background:var(--inset);border:1px solid var(--line);border-radius:var(--r)}
.srvbar .seg{flex-wrap:wrap}.srv .desc{font-size:14px;margin:2px 0}
/* the Running card: one row per container / server / agent, biggest first */
.run{list-style:none;padding:0;margin:0}.run li{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:4px 16px;align-items:center;padding:12px 0;border-bottom:1px solid var(--line)}
.run li:last-child{border:0;padding-bottom:0}.run li:first-child{padding-top:0}.run .nm{min-width:0;overflow-wrap:anywhere}
.run .nm .pill{margin-left:6px;vertical-align:1px}.run .num{font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap;font-size:14px}
.run .num .sub{display:block;font-size:12px}.run .act{justify-self:end;min-width:104px;text-align:right}.run .act.two{display:flex;gap:8px;align-items:flex-start}
.run li.bg{color:var(--mut)}.run-more>summary{cursor:pointer;color:var(--mut);font-size:13px;margin-top:12px;list-style:none}
.run-more>summary::-webkit-details-marker{display:none}.run-more[open]>summary{margin-bottom:12px}
.runall h3{display:flex;gap:12px;align-items:baseline;margin:20px 0 8px;font-size:15px}.runall h3:first-child{margin-top:0}
/* the Machines tab: one card per machine */
.mach .mh{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:4px 16px}.mach .mh h3{margin:0;font-size:16px}
.mach .mst{font-size:14px;display:flex;align-items:center;flex-wrap:wrap}.mach .mst .sub{flex-basis:100%;margin-top:2px}
.mach .ms{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px 20px;margin-top:16px}
.mach .m h4{margin:0 0 2px;font-size:13px;font-weight:500;color:var(--mut)}.mach .mv{font-size:17px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.mach .mv small{font-size:13px;color:var(--mut);font-weight:400}.mach .m .bar{margin-top:6px}.mach .m .sub{margin-top:4px;font-size:12px}
.jn{margin:0 0 12px;padding:0 0 12px;border-bottom:1px solid var(--line)}.jn p{margin:0 0 6px}.jn ul{margin:4px 0 8px}
.jf{display:block!important}.jf label{display:block;margin:0 0 12px}.jf label.ck{font-size:14px;color:var(--mut)}.mf.sub .linkbtn{font-size:13px}.jc{font-size:20px;letter-spacing:.04em;overflow-wrap:anywhere}
.mach .mw{margin-top:16px;padding-top:12px;border-top:1px solid var(--line);font-size:14px}.mach .mf{margin-top:8px}
form.skrepo .row{display:flex;gap:8px;align-items:center}form.skrepo input{flex:1;min-width:0;max-width:360px}
form.acsh{display:flex;flex-wrap:wrap;align-items:center;gap:4px 6px;margin:8px 0 0}form.acsh label{margin:0;flex-basis:100%}
form.acsh select{width:auto;max-width:calc(100% - 64px);text-overflow:ellipsis;padding:4px 8px;font-size:13px}
table.acct th[scope=row]{font-size:14px;color:var(--fg);font-weight:600;white-space:nowrap}table.acct td{min-width:150px;overflow-wrap:anywhere}
@media(max-width:560px){.tw:has(table.fr){margin:0;overflow:visible}table.fr{min-width:0!important}table.fr thead{display:none}
table.fr tr{display:block;border-bottom:1px solid var(--line);padding:10px 0}table.fr tr:last-child{border:0}
table.fr td{display:flex;flex-wrap:wrap;align-items:baseline;gap:0 6px;padding:4px 0;border:0;white-space:normal}
table.fr td::before{content:attr(data-label);flex:0 0 90px;color:var(--mut);font-size:13px}table.fr td .dot{align-self:center}table.fr td.fa{display:block;padding-top:8px}
table.fr td.fa::before{content:none}table.fr td:first-child{display:block;font-size:15px}table.fr td:first-child::before{content:none}}
table.acct tbody tr:last-child>*{border-bottom:0}table.acct .sdet{display:block;margin-top:4px;font-size:13px}table.acct .acsh{margin:0}
@media(max-width:560px){.tw:has(table.acct){margin:0;overflow:visible}table.acct{min-width:0!important}table.acct thead{display:none}
table.acct tr{display:block;border-bottom:1px solid var(--line);padding:10px 0}table.acct tr:last-child{border:0}
table.acct th[scope=row]{display:block;padding:0 0 4px;border:0}table.acct td{display:grid;grid-template-columns:96px 1fr;gap:8px;
min-width:0;padding:6px 0;border:0}table.acct td::before{content:attr(data-label);color:var(--mut);font-size:13px}
table.acct td[colspan]{display:block}table.acct td[colspan]::before{content:none}}
pre.logs{max-height:420px;white-space:pre-wrap;word-break:break-all;font-size:12px}
.hk .grid{display:flex;flex-wrap:wrap;gap:8px 20px;margin:8px 0}.hk .grid label{display:flex;align-items:center;gap:8px;margin:0;color:var(--fg);font-weight:400;min-height:32px}
.hk .when{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.hk .when input{width:auto}
.hk{display:block!important}.foot{margin:24px 0 0}.foot span{margin-right:8px}
@media (max-width:560px){main{padding:16px 16px 40px}.brand .host{display:none}.start{padding:20px}.sec,.card{padding:16px}
.box:not(.me){padding:20px;margin-top:8px}
details.sec{padding:0}details.sec>summary{padding:0 16px}details.sec>:not(summary){margin-left:16px;margin-right:16px}details.sec h3{margin-left:16px}details.sec[open]{padding-bottom:16px}
:root{--h:40px}button.sm,a.btn.sm,summary.btn.sm{min-height:40px;padding:0 14px;font-size:14px}input,textarea,select{font-size:16px}
header nav{margin:0 -10px}.inv input,.inv input.short{max-width:none;flex-basis:100%}.inv button{width:100%}.tabs a{padding:0 9px}.tabs{margin-left:-9px;margin-right:-16px;padding-right:16px}
.run li{grid-template-columns:minmax(0,1fr) auto}.run .act{grid-column:1/-1;justify-self:start;text-align:left}}
/* messages, who's here, phone alerts */
.msgs>.item{gap:2px}.msgs .mh{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px}
.msgs .item.unread .mh b::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--acc);margin-right:8px;vertical-align:2px}
.msgs .ctx{margin:6px 0 0;font-size:14px;white-space:pre-line}
.msgs .acts{align-items:center}.msgs .acts form{margin:0}
details.rp{display:inline-block}details.rp>summary,details.compose>summary{list-style:none;margin:0}
details.rp>summary::-webkit-details-marker,details.compose>summary::-webkit-details-marker{display:none}
details.rp[open]{display:block;flex-basis:100%;order:9}details.rp textarea,details.compose textarea{font-family:inherit;font-size:14px;height:80px}
details.rp form button{margin-top:8px}
details.compose{margin-top:16px}details.compose[open]>summary{margin-bottom:4px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:0 12px}@media(max-width:560px){.two{grid-template-columns:1fr}}
ul.pres{list-style:none;margin:0;padding:0}
ul.pres li{display:grid;grid-template-columns:minmax(120px,1fr) 2fr minmax(max-content,1fr);gap:4px 16px;align-items:center;padding:10px 0;border-bottom:1px solid var(--line);font-size:14px}
ul.pres li:first-child{padding-top:0}ul.pres .ac{color:var(--mut);font-size:13px;white-space:nowrap;display:flex;align-items:center;justify-self:end}
@media(max-width:560px){ul.pres li{grid-template-columns:1fr auto}ul.pres .st{grid-column:1/-1;order:3}}
.mystatus{margin-top:12px}.mystatus>summary{list-style:none}.mystatus>summary::-webkit-details-marker{display:none}.mystatus[open]>summary{margin-bottom:12px}form.status{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
form.status{align-items:flex-end}form.status .fld{flex:2 1 220px;min-width:0}form.status .fld+.fld{flex:1 1 160px}
form.status label{margin:0 0 4px;font-size:13px;font-weight:500}form.status input{width:100%;margin:0}form.status button{margin:0}
form.team .two{gap:0 12px}form.team button{margin-top:12px}
.tgrow{display:flex;gap:24px;align-items:flex-start;flex-wrap:wrap}.tgrow>div:first-child{flex:1 1 260px}
.qr{flex:none;text-align:center}.qrbox{display:inline-block;padding:8px;background:#fff;border-radius:8px;line-height:0}
.qrbox svg{width:180px;height:180px}.qr .sub{max-width:200px;margin:6px auto 0}
@media(max-width:560px){.qr{display:none}}
.note.hk-on{border-color:var(--okb)}.note.hk-on .ic{width:8px;height:8px;background:var(--ok)}
.rows .a{display:flex;flex-wrap:wrap;gap:8px}
.line.btns{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-start}.line.btns>.btn,.line.btns>form>button,.line.btns summary{margin-top:8px}
details.appd>summary{list-style:none}details.appd>summary::-webkit-details-marker{display:none}
details.appd[open]{flex-basis:100%}details.appd[open]>summary{margin-bottom:4px}
.appbox{border:1px solid var(--line);border-radius:var(--r);padding:12px 16px;margin-top:8px}.appbox p{margin:0}.appbox p+p{margin-top:8px}
form.status select{flex:1 1 160px;width:auto;margin:0}
/* dashboard tabs (one URL each) and cards: a button's result shows at the top of its own card */
.tabs .tsep{flex:none;width:1px;background:var(--line);margin:12px 4px}@media(min-width:561px){.tabs a{padding:0 7px}}
.blk{scroll-margin-top:16px}.blk>h2,.blk>.dash-h{margin:28px 0 12px}
.tabc>.blk:first-child>h2,.tabc>.blk:first-child>.dash-h{margin-top:0}.tabc>.start:first-child{margin-top:0}
.out:empty{display:none}.out>.note{margin:0 0 16px;background:var(--inset)}.start .out>.note{margin:0 0 12px}
.out>.card,.out>.logbox{border:0;border-bottom:1px solid var(--line);border-radius:0;background:none;padding:0 0 16px;margin:0 0 16px}
.logbox h3{margin:0 0 8px}.logbox pre.logs{margin:0}.logbox .lacts{display:flex;gap:8px 12px;flex-wrap:wrap;align-items:center;margin:10px 0 0}
td.fa{white-space:nowrap}td.fa>details.cf+details.cf{margin-left:6px}
details.cf{display:inline-block}summary.linkbtn{color:var(--acc);text-decoration:underline;text-underline-offset:2px;cursor:pointer;font-size:inherit}details.cf>summary{list-style:none;margin:0}details.cf>summary::-webkit-details-marker{display:none}
details.cf[open]{display:block;flex-basis:100%;order:9}details.cf[open]>summary{display:none}
.cfb{white-space:normal;min-width:240px;border:1px solid var(--line2);border-radius:var(--r);padding:12px 14px;background:var(--inset);max-width:620px}
.cfb>p{margin:0 0 10px;font-size:14px}.cfb .cfa{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.cfb .cfa form{margin:0}
.cfb label{margin:0 0 4px;font-size:13px}.cfb label+input,.cfb label+select{margin-bottom:10px}
.cfb a.cfx{font-size:13px}ul.sw{list-style:none;padding:0;margin:4px 0 0;font-size:13px;color:var(--mut)}ul.sw li{margin:2px 0}
ul.sw b{color:var(--fg);font-weight:500}ul.sw form{display:inline}.act .sub{white-space:normal}
ul.hkl{margin:0 0 8px;padding-left:20px;font-size:14px}ul.hkl li{margin:2px 0}pre.logs .le{color:var(--bad);font-weight:600}.attn{margin-left:6px}
ul.machines{list-style:none;padding:0;margin:8px 0}ul.machines li{margin:3px 0}ul.machines .ck{color:var(--ok);margin-right:6px}ul.machines li.no{padding-left:18px}
ol.steps3{margin:12px 0 4px;padding:0;list-style:none;counter-reset:st}
ol.steps3>li{position:relative;padding:0 0 16px 40px;counter-increment:st;max-width:82ch;color:var(--mut)}
ol.steps3>li::before{content:counter(st);position:absolute;left:0;top:-1px;width:26px;height:26px;border-radius:50%;
border:1px solid var(--line2);display:grid;place-items:center;font-size:13px;font-weight:600;color:var(--mut);background:var(--panel)}
ol.steps3>li.now{color:var(--fg)}ol.steps3>li.now::before{border-color:var(--acc);color:var(--acc)}
ol.steps3>li.done::before{content:"";border-color:var(--okb)}ol.steps3>li.done .ck{position:absolute;left:7px;top:6px;color:var(--ok)}
ol.steps3>li b{color:var(--fg)}ol.steps3>li:last-child{padding-bottom:0}ol.steps3 .line.btns{margin-top:4px}
details.adv{margin-top:16px;border-top:1px solid var(--line);padding-top:8px}details.adv>p{max-width:82ch}
.mwhy{margin:8px 0 0;font-size:14px;color:var(--fg)}
.mgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(460px,1fr));gap:12px;margin-bottom:12px}.mgrid>.card{margin:0}
@media(max-width:560px){.mgrid{grid-template-columns:1fr}.mach .ms{gap:16px 12px}.mach .mv small{display:block}
.tabs{--tp:clamp(3px,calc(6.67vw - 23px),12px);flex-wrap:wrap;overflow:visible;gap:0;margin:0 0 16px!important;padding:0!important}
.tabs a{padding:0 var(--tp)!important;font-size:clamp(12.5px,3.4vw,14px)}.tabs a:first-child,.tabs .tsep+a{padding-left:0!important}.tabs a .pill{margin-left:3px;padding:0 5px}
.tabs .tsep{flex-basis:100%;height:1px;width:auto;margin:0}
.run .nm>b{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}.run .nm .pill{margin-left:0;margin-right:6px}}
dl.gloss{margin:4px 0 0}dl.gloss dt{font-weight:600;font-size:14px;margin-top:12px}dl.gloss dd{margin:2px 0 0;font-size:14px;color:var(--mut)}
.needs .d b{font-weight:600}details.blk{margin-top:28px}
/* History: search, the list, one chat */
.hf{margin:0 0 16px}.hq{display:flex;gap:8px}.hq input{flex:1;min-width:0}.hq button{margin:0;flex:none}
.hr{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px;align-items:center}.hr select{width:auto;max-width:200px;min-height:30px;padding:2px 8px;font-size:13px}
.hc{margin:0}.hd{margin:20px 0 0;font-size:13px;font-weight:500;color:var(--mut)}
.hl{list-style:none;margin:0;padding:0}.hl>li{padding:12px 0;border-bottom:1px solid var(--line)}.hl>li:last-child{border:0}
.hl p{margin:2px 0 0;max-width:none}.ht{font-weight:500;color:var(--fg);text-decoration:none}.ht:hover{text-decoration:underline}
.hs{font-size:14px;color:var(--mut);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.hist mark{background:color-mix(in srgb,var(--warn) 30%,transparent);color:inherit;border-radius:3px;padding:0 1px}
.hist .tw{margin:8px 0}.hist .tw table{min-width:0}.hist th,.hist td{padding:8px 10px 8px 0}.hist td{vertical-align:top;overflow-wrap:anywhere}
.hb{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;margin-top:8px;font-size:14px}.hb a{overflow-wrap:anywhere}
.hp{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;margin:16px 0 0}
.tx{white-space:pre-wrap;overflow-wrap:anywhere;max-width:82ch}.hist pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:8px 0;max-width:100%}
.hm>summary{cursor:pointer;list-style:none}.hm>summary::-webkit-details-marker{display:none}.hm[open]>summary{display:none}
.lk{color:var(--acc);text-decoration:underline;text-underline-offset:2px;font-size:14px}
.hback{margin:0 0 8px;font-size:14px}.hn{margin:0;font-size:20px}.hgo{margin:12px 0 16px}.hgo textarea.prompt{height:150px;width:100%}.hgo .sdb{justify-items:stretch}
.turn{padding:20px 0;border-bottom:1px solid var(--line);scroll-margin-top:12px}.turn:last-child{border:0;padding-bottom:0}
.ask{background:var(--inset);border:1px solid var(--line);border-radius:var(--r);padding:10px 14px;margin:0 0 12px}.ask>.sub{margin:0 0 4px}
.turn.hit>.ask{border-color:var(--warnb)}
.hw{margin:0 0 12px;font-size:14px}.hw>summary{cursor:pointer;color:var(--mut)}.hw>ul{list-style:none;margin:8px 0 0;padding:0 0 0 14px;border-left:1px solid var(--line2)}
.hw li{padding:4px 0;overflow-wrap:anywhere}.hw li b{font-weight:500}.hw .mono{font-size:12.5px;color:var(--mut)}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation-duration:2s!important}}
"""
DASH_JS = r"""
const H=n=>{if(n==null)return'–';if(n<1048576)return'0 MB';n/=1048576;for(const u of['MB','GB','TB']){if(n<1000||u=='TB')return(u=='MB'||n>=100?n.toFixed(0):n.toFixed(1).replace(/\.0$/,''))+' '+u;n/=1024}};
const pct=(a,b)=>b?Math.min(100,100*a/b):0;
const cls=p=>p>90?'var(--bad)':p>70?'var(--warn)':'var(--acc)';
const bar=(p)=>`<div class="bar"><i style="width:${p}%;background:${cls(p)}"></i></div>`;
function spark(h){if(!h||h.length<2)return'';const w=110,ht=26,m=Math.max(100,...h.map(x=>x[1]));
const pts=h.map((x,i)=>`${(i/(h.length-1)*w).toFixed(1)},${(ht-x[1]/m*ht).toFixed(1)}`).join(' ');
return `<svg class="spark" width="${w}" height="${ht}"><polyline fill="none" stroke="var(--acc)" stroke-width="1.5" points="${pts}"/></svg>`}
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function tick(){
 let s;try{s=await (await fetch('/api/state')).json()}catch(e){document.getElementById('foot').textContent=
  "This machine isn't answering, so these numbers may be old. Trying again every few seconds.";return}
 const b=s.box, memUsed=b.mem_total-b.mem_avail, diskUsed=b.disk_total-b.disk_free;
 const lvl={calm:'ok',moderate:'warn',busy:'bad'}[b.level],word={calm:'Normal',moderate:'Busy',busy:'Overloaded'}[b.level]||b.level;
 document.getElementById('cards').innerHTML=`
 <div class="card"><h3>Status</h3><div class="big"><span class="pill ${lvl}">${word}</span></div>
  <div class="sub">Time spent waiting: CPU ${b.psi_cpu.toFixed(0)}% · memory ${b.psi_mem.toFixed(0)}% · disk ${b.psi_io.toFixed(0)}%</div></div>
 <div class="card"><h3>Load</h3><div class="big">${b.loadavg[0].toFixed(2)} <span class="sub">/ ${b.ncpu} cores</span></div>${bar(pct(b.loadavg[0],b.ncpu))}</div>
 <div class="card"><h3>Memory in use</h3><div class="big">${H(memUsed)} <span class="sub">/ ${H(b.mem_total)}</span></div>${bar(pct(memUsed,b.mem_total))}</div>
 <div class="card"><h3>Disk</h3><div class="big">${b.disk_total?H(diskUsed):'–'} <span class="sub">/ ${b.disk_total?H(b.disk_total):'not measured yet'}</span></div>${bar(pct(diskUsed,b.disk_total))}</div>`;
 const order={admin:0,friend:1,group:2,system:3};
 const rows=s.rows.sort((a,b)=>order[a.kind]-order[b.kind]||(b.cpu_pct||0)-(a.cpu_pct||0));
 document.getElementById('rows').innerHTML=rows.map(r=>{
  const cpuCap=r.cpu_quota_cores?r.cpu_quota_cores*100:b.ncpu*100;
  const memCap=r.mem_max||b.mem_total;
  const flags=[];
  if(r.kind!='friend')flags.push(`<span class="pill">${{admin:'owner',group:'shared by everyone',system:'the machine itself'}[r.kind]||esc(r.kind)}</span>`);
  if(r.status&&r.status!='active')flags.push(`<span class="pill bad">${esc(r.status)}</span>`);
  if(r.throttled)flags.push('<span class="pill warn">CPU limited</span>');
  if(r.mem_high&&r.mem>0.9*r.mem_high)flags.push('<span class="pill warn">memory near its limit</span>');
  const counted=r.disk!=null&&!r.disk_stale;
  const disk=r.disk==null?(r.kind=='friend'?'unknown':'–'):H(r.disk)+(r.disk_stale?' (last known)':'');
  if(counted&&r.over)flags.push('<span class="pill bad">over disk limit</span>');
  if((r.pending_deletions||[]).length)flags.push(`<span class="pill warn">${r.pending_deletions.length} project${r.pending_deletions.length>1?'s':''} soon archived</span>`);
  if(r.kind=='friend'&&!r.online)flags.push('<span class="pill">offline</span>');
  const svcs=(r.services||[]).map(x=>`<span class="pill ${x.state=='running'?'ok':x.state=='failed'?'bad':''}">${esc(x.name)}</span>`).join(' ');
  return `<tr><td><b>${esc(r.label)}</b> ${flags.join(' ')}</td>
  <td class="num mini">${(r.cpu_pct??0).toFixed(0)}% <span class="mut">/ ${cpuCap.toFixed(0)}%</span>${bar(pct(r.cpu_pct||0,cpuCap))}</td>
  <td>${spark(r.history)}</td>
  <td class="num mini">${H(r.mem)} <span class="mut">/ ${r.mem_max?H(r.mem_max):'–'}</span>${bar(pct(r.mem||0,memCap))}${r.mem_cache>(64<<20)?`<div class="mut">+ ${H(r.mem_cache)} reclaimable cache</div>`:''}</td>
  <td class="num">${r.pids??'–'}</td>
  <td class="num mini">${disk} <span class="mut">/ ${r.budget?H(r.budget):'–'}</span>${counted&&r.budget?bar(pct(r.disk,r.budget)):''}</td>
  <td class="num mut">${esc(r.ports||'')}</td><td>${svcs}</td></tr>`}).join('');
 const t=x=>new Date(x*1000).toLocaleString([], {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});
 document.getElementById('foot').textContent=`Automatic cleanup last ran ${s.janitor_ran?t(s.janitor_ran):'never'} · refreshed ${new Date().toLocaleTimeString()}`;
}
tick();setInterval(tick,5000);
"""
SRV_JS = """(function(){var c=document.currentScript.closest('[data-card=servers]');if(!c)return;
var L=c.querySelector('.srv[data-sortable]');if(!L)return;
function get(k,d){try{return localStorage.getItem('srv-'+k)||d}catch(e){return d}}
function put(k,v){try{localStorage.setItem('srv-'+k,v)}catch(e){}}
function apply(){var f=get('f','all');if(!c.querySelector('[data-sf="'+f+'"]'))f='all';var o=get('o','look'),items=[].slice.call(L.children);
items.sort(function(a,b){var A=a.dataset,B=b.dataset;
if(o==='mem')return B.mem-A.mem||A.rank-B.rank;if(o==='old')return(A.made||9e9)-(B.made||9e9);
if(o==='new')return B.made-A.made;if(o==='name')return A.name<B.name?-1:A.name>B.name?1:0;
return A.rank-B.rank||(A.made||9e9)-(B.made||9e9)});
var n=0;items.forEach(function(i){var d=i.dataset,ok=f==='all'||(f==='hackathon'?d.hack==='1':
f==='nodesc'?d.desc==='0':d.group===f);i.hidden=!ok;if(ok)n++;L.appendChild(i)});
c.querySelectorAll('[data-sf]').forEach(function(a){a.classList.toggle('on',a.dataset.sf===f)});
var so=c.querySelector('[data-so]');if(so){so.value=o;so.closest('label').hidden=false}
var e=c.querySelector('[data-srv-empty]');if(e)e.hidden=n>0}
c.addEventListener('click',function(ev){var a=ev.target.closest('[data-sf]');if(!a)return;
ev.preventDefault();put('f',a.dataset.sf);apply()});
c.addEventListener('change',function(ev){if(ev.target.matches('[data-so]')){put('o',ev.target.value);apply()}});
apply()})();"""
START_JS = r"""
(function(){
if(window.sbInit)return;window.sbInit=1;  // once per page, even when a swap brings this script back
function copyText(v){if(navigator.clipboard&&window.isSecureContext)return navigator.clipboard.writeText(v);
const t=document.createElement("textarea");t.value=v;t.style.position="fixed";t.style.opacity="0";
document.body.appendChild(t);t.select();try{document.execCommand("copy")}finally{t.remove()}return Promise.resolve()}
// one listener for the whole page, so buttons inside a card that was just swapped in work too
document.addEventListener("click",function(ev){
var b=ev.target.closest("[data-copy]");
if(b){const src=document.getElementById(b.getAttribute("data-copy"));if(!src)return;
const label=b.dataset.label||(b.dataset.label=b.textContent);b.textContent="Copied";
setTimeout(function(){b.textContent=label},2000);copyText(src.value).catch(function(){});return}
var x=ev.target.closest("[data-close]"),o=x&&x.closest("[data-out]");if(o){ev.preventDefault();o.innerHTML="";return}
var cx=ev.target.closest("[data-cancel]"),cd=cx&&cx.closest("details");if(cd){ev.preventDefault();cd.open=false}});
function each(l,f){Array.prototype.forEach.call(l,f)}
function scripts(el){each(el.querySelectorAll("script"),function(s){var n=document.createElement("script");
n.textContent=s.textContent;s.replaceWith(n)})}
function pristine(el){  // nothing typed or opened in it: safe to refresh with the server's newer copy
if(el.querySelector("details[open]"))return false;
return Array.prototype.every.call(el.querySelectorAll("input:not([type=hidden]),textarea,select"),function(i){
if(i.tagName==="SELECT")return Array.prototype.every.call(i.options,function(o){return o.selected===o.defaultSelected});
if(i.type==="checkbox"||i.type==="radio")return i.checked===i.defaultChecked;return i.value===i.defaultValue})}
function show(c){var r=c.querySelector("[data-out]>*");if(!r)return;r.setAttribute("tabindex","-1");
r.focus({preventScroll:true});var b=r.getBoundingClientRect();
if(b.top<0||b.bottom>innerHeight)r.scrollIntoView({block:b.height>innerHeight?"start":"nearest"})}
function swap(c,text){
var doc=new DOMParser().parseFromString(text,"text/html"),id=c.getAttribute("data-card");
var n=doc.querySelector('[data-card="'+id+'"]'),m=document.querySelector("main");
if(!n){var nm=doc.querySelector("main");if(!nm||!m)return false;m.innerHTML=nm.innerHTML;scripts(m);
var r=m.querySelector("[data-out]>*");if(r)r.scrollIntoView({block:"nearest"});return true}
var nn=document.importNode(n,true);c.replaceWith(nn);scripts(nn);
var ot=document.querySelector("nav.tabs"),nt=doc.querySelector("nav.tabs");  // new counts on the tabs
if(ot&&nt){var sl=ot.scrollLeft,t=document.importNode(nt,true);ot.replaceWith(t);t.scrollLeft=sl}
each(document.querySelectorAll("[data-card]"),function(o){if(o===nn||nn.contains(o)||o.contains(nn))return;
var k=doc.querySelector('[data-card="'+o.getAttribute("data-card")+'"]');
if(k&&pristine(o)){var y=document.importNode(k,true);o.replaceWith(y);scripts(y)}});
show(nn);return true}
function spin(f,b,on){if(b&&!b.classList.contains("linkbtn"))b.classList.toggle("busy",on);
each(f.querySelectorAll("button"),function(x){x.disabled=on})}
document.addEventListener("submit",function(ev){
if(ev.defaultPrevented)return;var f=ev.target,b=ev.submitter||f.querySelector("button");
if(f.hasAttribute("data-busy")){var w=document.getElementById("start-busy");if(w)w.hidden=false}
var c=f.closest("[data-card]");
if(!c||(f.getAttribute("method")||"").toLowerCase()!=="post"||!window.fetch||!window.DOMParser){
// a normal page load: a spinner on the clicked button meanwhile (never a check mark)
if(b&&!b.classList.contains("linkbtn"))b.classList.add("busy");
setTimeout(function(){each(f.querySelectorAll("button"),function(x){x.disabled=true})},0);return}
ev.preventDefault();  // (f.action would be the hidden input named "action": read the attribute)
var body=new URLSearchParams(new FormData(f));body.set("_card",c.getAttribute("data-card"));
var nav=document.querySelector("nav.tabs");if(nav)body.set("_tab",nav.getAttribute("data-cur"));
spin(f,b,true);
fetch(f.getAttribute("action")||location.pathname,{method:"POST",body:body,headers:{"X-Requested-With":"fetch"},credentials:"same-origin"})
.then(function(r){if((r.headers.get("Content-Type")||"").indexOf("text/html")<0)throw new Error("not a page");return r.text()})
.then(function(t){if(!swap(c,t))throw new Error("no page")})
.catch(function(){spin(f,b,false);var o=c.querySelector("[data-out]");if(o){o.innerHTML=window.SB_FAIL||"";show(c)}})
.then(function(){window.sbDone=(window.sbDone||0)+1})});
window.addEventListener("pageshow",function(ev){if(ev.persisted)each(document.querySelectorAll("button.busy"),function(b){
b.classList.remove("busy");b.disabled=false})});
// the tab bar: keep the current tab in sight on a phone; old #card links move to the tab that card is on now
var nav=document.querySelector("nav.tabs");
if(nav){var a=nav.querySelector("[aria-current]");if(a&&a.offsetLeft+a.offsetWidth>nav.clientWidth)nav.scrollLeft=a.offsetLeft-24;
var h=location.hash.slice(1);if(h&&!/[?&]tab=/.test(location.search)){var map={};
try{map=JSON.parse(nav.getAttribute("data-hash")||"{}")}catch(e){}
var t=map[h];if(t&&t!==nav.getAttribute("data-cur"))location.replace(location.pathname+"?tab="+t+location.hash)}}
// back from connecting the T3 app: show how to open it
function openApp(){if(!/^#(app|adv|words)$/.test(location.hash))return;
const d=document.getElementById(location.hash.slice(1))||document.getElementById("app")||document.getElementById("adv");if(!d)return;
for(var p=d;p;p=p.parentElement)if(p.tagName==="DETAILS")p.open=true;d.scrollIntoView({block:"center"})}
openApp();window.addEventListener("hashchange",openApp);
})();
"""
