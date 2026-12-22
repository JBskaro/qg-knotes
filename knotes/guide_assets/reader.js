// SPDX-License-Identifier: GPL-3.0-only
const ru = document.documentElement.lang === 'ru';
const t = (a,b) => ru?a:b;
const one = (selector,root=document) => root.querySelector(selector);
const all = (selector,root=document) => [...root.querySelectorAll(selector)];
function add(parent,tag,txt='') {
  const node=document.createElement(tag);
  node.textContent=txt;
  parent.append(node);
  return node;
}
function action(parent,label,fn) {
  const btn=add(parent,'button',label);
  btn.dataset.ui='1';
  btn.onclick=async()=>{
    btn.disabled=true;
    try { await fn(); } catch(e) { alert(e.message); }
    finally { btn.disabled=false; }
  };
  return btn;
}
function pick(accept,fn) {
  const input=document.createElement('input');
  input.type='file';
  input.accept=accept;
  input.onchange=()=>{if(input.files[0]) fn(input.files[0]).catch(e=>alert(e.message));};
  input.click();
}
const modal = add(document.body,'dialog');
modal.dataset.ui='1';
function openModal() {
  modal.replaceChildren();
  action(modal,t('Закрыть','Close'),()=>modal.close());
  modal.showModal();
}
modal.onclick=e=>{if(e.target===modal) modal.close();};
modal.onclose=()=>{
  const player=one('video',modal);
  if(player) {player.pause();URL.revokeObjectURL(player.src);}
  modal.replaceChildren();
};
function zoom(figure) {
  openModal();
  const copy=figure.cloneNode(true);
  modal.append(copy);
  const mark=one('i',copy);
  if(mark) {
    const x=parseFloat(mark.style.left)+parseFloat(mark.style.width)/2;
    const y=parseFloat(mark.style.top)+parseFloat(mark.style.height)/2;
    const scale=Math.min(3,85/Math.max(parseFloat(mark.style.width),parseFloat(mark.style.height)));
    if(scale>1) {
      copy.style.transformOrigin=x+'% '+y+'%';
      copy.style.transform='scale('+scale+')';
    }
  }
  copy.onclick=()=>copy.style.transform ? copy.style.transform='' : modal.close();
}
let archive;
async function play(step,file) {
  const d=step.dataset;
  let media=file;
  if(file.name.toLowerCase().endsWith('.zip')) {
    if(!d.offset) throw Error(t('Выберите исходный ролик.','Select the original video.'));
    const pos=Number(d.offset);
    const header=new DataView(await file.slice(pos,pos+30).arrayBuffer());
    const start=pos+30+header.getUint16(26,true)+header.getUint16(28,true);
    const end=start+Number(d.size);
    const filename=new TextDecoder().decode(await file.slice(pos+30,pos+30+header.getUint16(26,true)).arrayBuffer());
    if(header.getUint32(0,true)!==0x04034b50 || header.getUint16(8,true)!==0 || end>file.size ||
       filename.split('/').pop()!==d.name) throw Error(t('Выберите архив этого урока.','Select the original archive.'));
    media=file.slice(start,end,'video/mp4');
    archive=file;
  }
  openModal();
  const video=add(modal,'video');
  video.controls=true;
  video.onloadedmetadata=()=>{video.currentTime=Number(d.at);video.play().catch(()=>{});};
  video.onerror=()=>add(modal,'p',t('Браузер не смог открыть видео.','Could not play this file.'));
  video.src=URL.createObjectURL(media);
}
let dirty=false;
function changed(value=true) {
  dirty=value;
  saveCopy.textContent=t('Сохранить копию','Save copy')+(dirty?' *':'');
}
window.addEventListener('beforeunload',event=>{
  if(dirty) {event.preventDefault();event.returnValue=true;}
});
function save() {
  cancelDrawing();
  const doc=document.documentElement.cloneNode(true);
  all('[data-ui]',doc).forEach(n=>n.remove());
  const live=all('[contenteditable]');
  all('[contenteditable]',doc).forEach((el,i)=>{
    el.textContent=live[i].innerText;
    el.removeAttribute('contenteditable');
  });
  one('body',doc).classList.remove('editing');
  one('title',doc).textContent=one('h1',doc).textContent;
  download('guide.html',new Blob(['<!doctype html>',doc.outerHTML],{type:'text/html;charset=utf-8'}));
  changed(false);
}
function makeEditable() {
  cancelDrawing();
  const enabled=document.body.classList.toggle('editing');
  for(const el of all('article h1,article h2,article h3,article p,article code')) {
    el.contentEditable=enabled?'plaintext-only':'false';
    el.oninput=()=>{
      changed();
      if(el.tagName==='H2') one('a[href="#'+el.parentNode.id+'"]').textContent=el.innerText;
      if(el.tagName==='H3') all('nav strong')[all('article h3').indexOf(el)].textContent=el.innerText;
    };
  }
  edit.textContent=enabled?t('Готово','Done'):t('Изменить','Edit');
}
async function replaceImage(figure,file) {
  if(!['image/jpeg','image/png','image/webp'].includes(file.type)||file.size>20000000) throw Error(t('Выберите изображение до 20 МБ','Select an image up to 20 MB'));
  const bitmap=await createImageBitmap(file);
  const canvas=document.createElement('canvas');
  const ratio=Math.min(1,2400/Math.max(bitmap.width,bitmap.height));
  canvas.width=bitmap.width*ratio;
  canvas.height=bitmap.height*ratio;
  canvas.getContext('2d').drawImage(bitmap,0,0,canvas.width,canvas.height);
  bitmap.close();
  cancelDrawing();
  changed();
  one('img',figure).src=canvas.toDataURL('image/jpeg',.95);
  one('i',figure)?.remove();
}
let cancelDrawing=()=>{};
document.addEventListener('keydown',e=>{if(e.key==='Escape') cancelDrawing();});
function markArea(figure) {
  const active=figure.classList.contains('drawing');
  cancelDrawing();
  if(active) return;
  const previous=one('i',figure);
  figure.classList.add('drawing');
  let box;
  cancelDrawing=()=>{
    box?.remove();
    figure.classList.remove('drawing');
    figure.onpointerdown=figure.onpointermove=figure.onpointerup=figure.onpointercancel=null;
    cancelDrawing=()=>{};
  };
  figure.onpointerdown=e=>{
    if(!e.isPrimary||e.button!==0||box) return;
    e.preventDefault();
    figure.setPointerCapture(e.pointerId);
    const rect=figure.getBoundingClientRect();
    box=add(figure,'i');
    function move(ev) {
      const px=Math.min(rect.right,Math.max(rect.left,ev.clientX));
      const py=Math.min(rect.bottom,Math.max(rect.top,ev.clientY));
      box.style.left=(Math.min(px,e.clientX)-rect.left)*100/rect.width+'%';
      box.style.top=(Math.min(py,e.clientY)-rect.top)*100/rect.height+'%';
      box.style.width=Math.abs(px-e.clientX)*100/rect.width+'%';
      box.style.height=Math.abs(py-e.clientY)*100/rect.height+'%';
      pointTo(box);
    }
    figure.onpointermove=move;
    figure.onpointercancel=cancelDrawing;
    figure.onpointerup=ev=>{
      move(ev);
      if(box.offsetWidth>=10&&box.offsetHeight>=10) {
        previous?.remove();
        box=null;
        changed();
      }
      figure.addEventListener('click',suppressClick,{once:true,capture:true});
      function suppressClick(event) {event.stopImmediatePropagation();}
      setTimeout(()=>figure.removeEventListener('click',suppressClick,true),100);
      cancelDrawing();
    };
  };
}
const bar=add(document.body,'aside');
document.body.prepend(bar);
bar.dataset.ui='1';
const edit=action(bar,t('Изменить','Edit'),makeEditable);
const saveCopy=action(bar,t('Сохранить копию','Save copy'),save);
action(bar,'Word',()=>exportGuide(true));
action(bar,'PDF',()=>window.print());
action(bar,'Markdown',()=>exportGuide(false));
function previewFrame(anchor,figure) {
  function show() {
    hide();
    const card=figure.cloneNode(true);
    card.className='frame-preview';
    card.dataset.ui='1';
    document.body.append(card);
    const box=anchor.getBoundingClientRect();
    card.style.left=Math.max(8,Math.min(box.right+8,innerWidth-card.offsetWidth-8))+'px';
    card.style.top=Math.max(8,Math.min(box.top,innerHeight-card.offsetHeight-8))+'px';
  }
  function hide() { one('.frame-preview')?.remove(); }
  for(const event of ['mouseenter','focus']) anchor.addEventListener(event,show);
  for(const event of ['mouseleave','blur','click']) anchor.addEventListener(event,hide);
}
for (const step of all('section>div')) {
  const figure=one('figure',step);
  if(one('i',figure)) pointTo(one('i',figure));
  const entry=one('nav a[href="#'+step.id+'"]');
  if(entry) previewFrame(entry,figure);
  previewFrame(one('time',step),figure);
  figure.onclick=()=>{if(!figure.classList.contains('drawing')) zoom(figure);};
  const tools=add(step,'footer');
  tools.dataset.ui='1';
  action(tools,t('Заменить кадр','Replace picture'),()=>pick('image/jpeg,image/png,image/webp',f=>replaceImage(figure,f)));
  action(tools,t('Выделить область','Highlight area'),()=>markArea(figure));
  action(tools,t('Убрать рамку','Clear highlight'),()=>{
    cancelDrawing();
    const box=one('i',figure);
    if(box) {box.remove();changed();}
  });
  if(step.dataset.name) {
    const btn=action(step,t('▶ К моменту видео','▶ Play from here'),()=>{
      if(archive && step.dataset.offset) return play(step,archive).catch(e=>{archive=null;throw e;});
      pick(step.dataset.offset?'video/*,.zip':'video/*',f=>play(step,f));
    });
    btn.title=step.dataset.name;
    one('time',step).after(btn);
  }
  const code=one('code',step);
  if(code) {
    const copy=action(step,t('Копировать код','Copy code'),async()=>{
      await navigator.clipboard.writeText(code.innerText);
      copy.textContent='✓';
      setTimeout(()=>copy.textContent=t('Копировать код','Copy code'),1200);
    });
    code.parentNode.after(copy);
  }
}