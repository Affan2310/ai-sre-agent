// Clicks the real buttons on the live pages in jsdom (no browser). Needs: npm i jsdom
// Usage: GOOGLE_CLOUD_PROJECT=... node ui.mjs SHOP_URL AGENT_URL 1|2|3   The passcode is read from Secret Manager and never printed.
import {JSDOM} from 'jsdom'; import {execFileSync} from 'node:child_process';
const [shop,agent,option]=process.argv.slice(2);
const code=execFileSync('gcloud',['secrets','versions','access','latest','--secret=demo-passcode','--project='+process.env.GOOGLE_CLOUD_PROJECT],{stdio:['ignore','pipe','ignore']}).toString();
const errs=[];
async function open(u){const d=await JSDOM.fromURL(u,{runScripts:'dangerously',pretendToBeVisual:true,beforeParse(w){w.fetch=(p,o)=>fetch(new URL(p,u),o);w.TextDecoder=TextDecoder;w.Element.prototype.scrollIntoView=()=>{};w.addEventListener('error',e=>errs.push(e.message))}});return d.window}
const until=async(f,s)=>{for(let i=0;i<s*4;i++){if(f())return;await new Promise(r=>setTimeout(r,250))}throw Error('timed out')};
let w=await open(shop);const $=i=>w.document.getElementById(i),all=q=>[...w.document.querySelectorAll(q)];
$('pc').value=code;$('b'+option).click();await until(()=>/Done\.|problem|correct/.test($('out').textContent),70);console.log(all('#out div').map(x=>x.textContent).join('\n'));
w=await open(agent);await until(()=>all('.inc').length>0,20);const before=all('.inc').length;
$('pc').value=code;$('f').dispatchEvent(new w.Event('submit',{cancelable:true,bubbles:true}));let live=0;
await until(()=>{if($('go').disabled)live=Math.max(live,$('steps').children.length);return !$('go').disabled},200);await until(()=>all('.inc').length>before||before===20,15).catch(()=>{});
console.log('STEPS\n'+all('#steps li').map(l=>' '+l.className+': '+l.firstChild.textContent+' | '+(l.querySelector('small')?.textContent??'')).join('\n'));
console.log('state:',$('state').textContent,'| steps shown live:',live,'| history rows:',before,'->',all('.inc').length);
console.log('REPORT\n'+all('#report .card').map(c=>[...c.querySelectorAll('h2,.badge,.title,.note,.cause,p.mute,.fact,blockquote,small,.t,li,pre,a,h3,h3+div')].map(x=>x.textContent).join('\n  ')).join('\n---\n'));
const newest=all('#report .title')[0]?.textContent;all('.inc')[1]?.click();await until(()=>all('#report .title')[0]&&all('#report .title')[0].textContent!==newest,15).catch(()=>{});
console.log('opened past incident:',all('#report .title')[0]?.textContent);
console.log('passcode in page text:',w.document.body.textContent.includes(code),'| JS errors:',errs);process.exit(0);
