const assert=require('node:assert/strict');
const ids={};
class Element {
 constructor(){this.style={};this.dataset={};this.classList={add(){},remove(){},toggle(){}};this.children=[];this.checked=false;}
 append(...items){this.children.push(...items)}
 replaceChildren(){this.children=[]}
 addEventListener(){}
 setAttribute(){}
 removeAttribute(){}
 querySelectorAll(){return []}
 focus(){}
}
const document={createElement:()=>new Element(),createTextNode:x=>x,getElementById:id=>ids[id]??=new Element(),querySelector:()=>new Element(),querySelectorAll:()=>[],addEventListener(){}};
const requestAnimationFrame=fn=>fn(),clearTimeout=()=>{},setTimeout=()=>0;
let output='';
const navigator={clipboard:{writeText:async x=>{output=x}}};
const sample={unavailable:false,tool:'WorkBuddy',session_id:'sample',title:'sample',path:'first.jsonl',format:'jsonl',required_paths:['first.jsonl','second.jsonl'],paths:['first.jsonl','second.jsonl'],messages:[{id:1,text:'装备编号',role:'user',position:0},{id:2,text:'重量计算',role:'assistant',position:330}],message_total:342,truncated:true};
async function fetch(url){return {ok:true,json:async()=>sample}}
const script=require('fs').readFileSync('ui.html','utf8').split('<script>')[1].split('</script>')[0];
eval(script.replace("pollStatus();$('query').focus();","")+`
;(async()=>{
state.query='装备编号 重量计算';state.results=[{...sample}];
await selectResult(0);
assert.equal($('detailMeta').textContent,'本地记录');
assert.equal($('copyPath').disabled,false);
await checkedCopy(true);
assert(output.includes('first.jsonl\\nsecond.jsonl')&&output.includes('sample'));
await selectResult(0,0);
assert($('pages').children.some(e=>e.textContent==='下一页'));
sample.unavailable=true;
await selectResult(0);
assert.equal($('copyPath').disabled,true);
console.log('preview, two copied paths, paging and missing-file state OK');
})()
`);