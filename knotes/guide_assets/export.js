// SPDX-License-Identifier: GPL-3.0-only
function download(filename, data) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(data);
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

// ZIP store only: the screenshots already contain compressed JPEG data.
function zip(files) {
  const encoder = new TextEncoder();
  const blocks = [], directory = [];
  let offset = 0, size = 0;
  const crcTable = Uint32Array.from({length:256}, (_, n) => {
    for(let i=0;i<8;i++) n = (n >>> 1) ^ ((n & 1) ? 0xedb88320 : 0);
    return n;
  });
  const u16 = n => [n & 255, n >>> 8 & 255];
  const u32 = n => [...u16(n), ...u16(n >>> 16)];
  for (const [path, content] of Object.entries(files)) {
    const name = encoder.encode(path);
    const bytes = typeof content === 'string' ? encoder.encode(content) : content;
    let crc = -1;
    for (const b of bytes) crc = (crc >>> 8) ^ crcTable[(crc ^ b) & 255];
    const fields = [20,0,0,8,0,0,0,0,33,0,...u32(~crc),...u32(bytes.length),...u32(bytes.length),...u16(name.length),0,0];
    const header = new Uint8Array([80,75,3,4,...fields,...name]);
    const entry = new Uint8Array([80,75,1,2,20,0,...fields,...new Array(10).fill(0),...u32(offset),...name]);
    blocks.push(header, bytes);
    directory.push(entry);
    offset += header.length + bytes.length;
    size += entry.length;
  }
  const count = u16(directory.length);
  const end = new Uint8Array([80,75,5,6,0,0,0,0,...count,...count,...u32(size),...u32(offset),0,0]);
  return new Blob([...blocks,...directory,end], {type:'application/zip'});
}

function xml(text) {
  return text.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g,'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
}
function paragraph(text, size=22) {
  return '<w:p><w:r><w:rPr><w:sz w:val="'+size+'"/></w:rPr><w:t xml:space="preserve">'+
    xml(text).replaceAll('\n','</w:t><w:br/><w:t xml:space="preserve">')+'</w:t></w:r></w:p>';
}
const office = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';
const drawing = 'http://schemas.openxmlformats.org/drawingml/2006/';
function picture(id, img) {
  const w = Math.min(5450000, 6200000 * img.naturalWidth/img.naturalHeight) | 0;
  const h = Math.round(w * img.naturalHeight / img.naturalWidth);
  const dims = ' cx="'+w+'" cy="'+h+'"';
  return '<w:p><w:r><w:drawing><wp:inline><wp:extent'+dims+'/><wp:docPr id="'+id+'" name="Step '+id+'"/>'+
    '<a:graphic><a:graphicData uri="'+drawing+'picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="'+id+'" name="Screenshot"/>'+
    '<pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:embed="id'+id+'"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'+
    '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext'+dims+'/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'+
    '</pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>';
}
function packWord(files, body, links) {
  const rels = rows => '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'+rows+'</Relationships>';
  files['_rels/.rels'] = rels('<Relationship Id="doc" Type="'+office+'/officeDocument" Target="word/document.xml"/>');
  files['word/_rels/document.xml.rels'] = rels(links);
  files['[Content_Types].xml'] = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'+
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'+
    '<Default Extension="jpg" ContentType="image/jpeg"/>'+
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>';
  files['word/document.xml'] = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="'+office+
    '" xmlns:a="'+drawing+'main" xmlns:wp="'+drawing+'wordprocessingDrawing" xmlns:pic="'+drawing+'picture"><w:body>'+body+'</w:body></w:document>';
}
function pointTo(box) {
  const x = parseFloat(box.style.left);
  const end = x + parseFloat(box.style.width);
  box.classList.toggle('flip', x < 100-end);
  box.classList.toggle('wide', Math.max(x,100-end)<9);
}
function screenshot(img) {
  const box = img.parentNode.querySelector('i');
  if (!box) return img.src;
  const canvas = document.createElement('canvas');
  canvas.width = img.naturalWidth;
  canvas.height = img.naturalHeight;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(img,0,0);
  ctx.strokeStyle = '#db4124';
  ctx.lineWidth = 4;
  const [x,y,w,h]=['left','top','width','height'].map((k,i)=>parseFloat(box.style[k])*(i%2?canvas.height:canvas.width)/100);
  ctx.strokeRect(x,y,w,h);
  if (!box.classList.contains('wide')) {
    const flip=box.classList.contains('flip');
    const scale=Math.min(1.6,canvas.width/800);
    ctx.translate(flip ? x+w+5 : x-5,y+h/2);
    ctx.scale(flip ? -scale : scale,scale);
    ctx.fillStyle=ctx.strokeStyle;
    ctx.fill(new Path2D('M0 0 L-17 -11 L-17 -3 L-42 -3 L-42 3 L-17 3 L-17 11 Z'));
  }
  return canvas.toDataURL('image/jpeg',.95);
}
async function exportGuide(word) {
  const files = {};
  let body = '', md = '', links = '', id = 0;
  for (const el of document.querySelectorAll('article h1,article h2,article h3,article p,article code,article time,article img')) {
    if (el.tagName !== 'IMG') {
      const prefix = ({H1:'# ',H3:'## ',H2:'### '})[el.tagName] || '';
      const value = el.innerText;
      const fence = '~'.repeat(Math.max(3,...(value.match(/~+/g)||[]).map(s=>s.length+1)));
      md += (el.tagName==='CODE' ? fence+'\n'+value+'\n'+fence : prefix+value.replace(/[\\<>[\]!*_~#]/g,'\\$&'))+'\n\n';
      body += paragraph(value, ({H1:36,H3:31,H2:27,TIME:18,CODE:18})[el.tagName]);
      continue;
    }
    if (!el.complete) await el.decode();
    if (!el.naturalWidth) throw Error(t("Кадр недоступен","Screenshot unavailable"));
    const name = 'media/'+(++id)+'.jpg';
    files[(word?'word/':'')+name] = Uint8Array.from(atob(screenshot(el).split(',')[1]), c=>c.charCodeAt(0));
    md += '![Step '+id+']('+name+')\n\n';
    links += '<Relationship Id="id'+id+'" Type="'+office+'/image" Target="'+name+'"/>';
    body += picture(id,el);
  }
  if (word) packWord(files, body, links);
  else files['guide.md'] = md;
  download(word?'guide.docx':'guide-markdown.zip',zip(files));
}