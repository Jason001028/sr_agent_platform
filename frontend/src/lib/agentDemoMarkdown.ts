import { renderMarkdown } from './markdown';

export type DemoRow = { text:string; kind:'body'|'title'|'code'|'quote'|'table' };

// Use an inert template. Never attach message HTML or fetch linked images.
export function markdownRows(source:string, redact:(text:string)=>string):DemoRow[] {
  const template=document.createElement('template');
  template.innerHTML=renderMarkdown(source);
  const rows:DemoRow[]=[];
  function add(text:string,kind:DemoRow['kind']) {
    for(const line of text.split('\n')) {
      const value=kind==='code'?line.replace(/\t/g,'    '):line.trimEnd();
      if(value || kind==='code') rows.push({text:redact(value),kind});
    }
  }
  function inline(node:Node):string {
    if(node.nodeType===3) return node.textContent ?? '';
    const el=node as Element;
    if(el.tagName==='BR') return '\n';
    if(el.tagName==='IMG') return el.getAttribute('alt') || '[图片]';
    if(el.tagName==='INPUT') return el.hasAttribute('checked')?'☑ ':'☐ ';
    if(el.tagName==='DEL') return '（已删除：'+el.textContent+'）';
    return Array.from(el.childNodes,inline).join('');
  }
  function walk(parent:ParentNode,prefix='',kind:DemoRow['kind']='body',depth=0) {
    let text='';
    function flush(){
      if(text.trim()) { add(prefix+text.trim(),kind); prefix=''; }
      text='';
    }
    for(const node of parent.childNodes) {
      const el=node as Element;
      const tag=el.tagName;
      if(!/^(H[1-6]|P|PRE|UL|OL|BLOCKQUOTE|TABLE|HR)$/.test(tag)) { text+=inline(node); continue; }
      flush();
      if(tag==='UL'||tag==='OL') {
        let index=Number(el.getAttribute('start')??1);
        for(const li of el.children) {
          const bullet=tag==='OL'?`${index++}. `:li.firstElementChild?.tagName==='INPUT'?'':'• ';
          walk(li,'  '.repeat(depth)+bullet,kind,depth+1);
        }
      } else if(tag==='PRE') add((el.textContent??'').replace(/\n$/,''),'code');
      else if(tag==='BLOCKQUOTE') walk(el,'','quote',depth);
      else if(tag==='TABLE') {
        for(const tr of el.querySelectorAll('tr')) add(Array.from(tr.children,inline).join('  │  '),tr.querySelector('th')?'title':'table');
      } else if(tag!=='HR') {
        add(prefix+inline(el),tag.startsWith('H')||el.firstElementChild?.tagName==='STRONG'?'title':kind);
        prefix='';
      }
    }
    flush();
  }
  walk(template.content);
  return rows;
}
