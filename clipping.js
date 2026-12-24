const clipNames=new Map();
const token=document.querySelector('meta[name="app-token"]').content, selections=new Map();
let focusId=location.hash.startsWith('#clip=')?location.hash.slice(6):null;
let sharedLinks=[],linksSignature='',captureSignature='',toastTimer,refreshing=false,playerLink=null,lastWakeSaved=null;
// Measure only the current visit to the recorder, using the browser's monotonic clock.
let recorderFocusedSince=0,recorderFocused=document.hasFocus()&&!document.hidden;
function trackRecorderFocus(){
 const focused=document.hasFocus()&&!document.hidden;
 if(focused&&!recorderFocused)recorderFocusedSince=performance.now();
 recorderFocused=focused;
}
window.addEventListener('focus',trackRecorderFocus);
window.addEventListener('blur',trackRecorderFocus);
document.addEventListener('visibilitychange',trackRecorderFocus);
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const icon=(id,size=13)=>`<svg width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.4" viewBox="0 0 24 24" aria-hidden="true"><use href="#i-${id}"/></svg>`;
const fmt=n=>n>=3600?`${Math.round(n/3600)} hr`:n>=60?`${Math.round(n/60)} min`:`${Math.round(n||0)} sec`;
const clock=n=>`${Math.floor((n||0)/60)}:${String(Math.floor((n||0)%60)).padStart(2,'0')}`;
const shareUrl=link=>link.watch_url||link.url;
const title=link=>link.title||`Moment · ${new Date(link.created*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}`;
function toast(message){$('toast').textContent=message;$('toast').classList.remove('hidden');clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),4000)}
async function api(path,data){const r=await fetch('/api/'+path,{method:data===undefined?'GET':'POST',headers:{'X-ClipLoop-Token':token,'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});const value=await r.json();if(!r.ok)throw Error(value.error||'Request failed');return value}
async function copyLinks(text){try{await navigator.clipboard.writeText(text);toast(text.includes('\n')?'Links copied.':'Link copied.')}catch{const input=document.createElement('textarea');input.value=text;document.body.appendChild(input);input.select();const copied=document.execCommand('copy');input.remove();toast(copied?'Link copied.':'Open the video and copy its address.')}}
function openPlayer(link){playerLink=link;$('player-title').textContent=title(link);$('player-info').textContent=`${fmt(link.seconds)} · ${new Date(link.created*1000).toLocaleDateString()} · ${link.host||'Shared video'}`;$('player-open').href=shareUrl(link);const video=$('player');video.poster=link.thumbnail_url||'';$('player-dialog').showModal();video.src=link.url;video.play().catch(()=>{})}
function closePlayer(){$('player').pause();$('player').removeAttribute('src');$('player').load();playerLink=null}
function renderLinks(force=false){
 const query=$('search').value.trim().toLowerCase();
 const links=sharedLinks.filter(link=>`${title(link)} ${new Date(link.created*1000).toLocaleString()}`.toLowerCase().includes(query));
 const signature=JSON.stringify([links,query]);$('link-count').textContent=sharedLinks.length;$('copy-all').disabled=!sharedLinks.length;
 if(!force&&signature===linksSignature)return;linksSignature=signature;const list=$('links');list.replaceChildren();
 if(!links.length){list.innerHTML=`<div class="empty">${icon('crop',30)}<h3>${query?'No clips found.':'No clips yet.'}</h3><p>${query?'Try another date or time.':'Capture a replay to add a clip.'}</p></div>`;return}
 for(const link of links){
  const item=document.createElement('article');item.className='video-card';
  item.innerHTML=`<button class="poster" aria-label="Play ${esc(title(link))}"><span class="poster-placeholder">${icon('crop',39)}</span>${link.thumbnail_url?`<img src="${esc(link.thumbnail_url)}" alt="" loading="lazy" referrerpolicy="no-referrer">`:`<video src="${esc(link.url)}" preload="metadata" muted playsinline aria-hidden="true"></video>`}<span class="play">${icon('play',17)}</span><span class="duration">${clock(link.seconds)}</span></button><div class="card-body"><div class="clip-title">${esc(title(link))}</div><div class="clip-meta"><span>${esc(new Date(link.created*1000).toLocaleDateString([],{month:'short',day:'numeric'}))}</span><span>${link.width&&link.height?`${link.height}p · MP4`:'MP4 VIDEO'}</span>${link.auto?'<span>SERANA WAKE</span>':''}</div><div class="card-bottom"><button class="rename-link text-button">Rename</button><button class="copy-link">${icon('copy',12)}Copy link</button><a class="open-link" href="${esc(link.url)}" target="_blank" rel="noopener noreferrer" aria-label="Open ${esc(title(link))}">OPEN ↗</a></div></div>`;
  item.querySelector('.rename-link').onclick=async()=>{const name=prompt('Clip name',title(link));if(name===null)return;try{await api('rename',{id:link.id,title:name});await refresh();toast('Clip renamed. Copy its updated share link.')}catch(e){toast(e.message)}};
  item.querySelector('.open-link').href=shareUrl(link);item.querySelector('.poster').onclick=()=>openPlayer(link);item.querySelector('.copy-link').onclick=()=>copyLinks(shareUrl(link));const image=item.querySelector('img');if(image)image.onerror=()=>image.remove();const preview=item.querySelector('video');if(preview){preview.onerror=()=>preview.remove();preview.addEventListener('loadedmetadata',()=>{preview.muted=true;if(Number.isFinite(preview.duration))preview.currentTime=Math.min(1,Math.max(0,preview.duration-.1))},{once:true});item.querySelector('.poster').onmouseenter=()=>{if(!matchMedia('(prefers-reduced-motion: reduce)').matches)preview.play().catch(()=>{})};item.querySelector('.poster').onmouseleave=()=>preview.pause()}list.appendChild(item);
 }
}
function renderCaptures(data){
 const captures=data.captures.filter(c=>!['shared','saved','discarded','expired'].includes(c.state));$('pending-section').classList.toggle('hidden',!captures.length);$('capture-count').textContent=captures.length;
 const signature=JSON.stringify([captures,data.options]);if(signature===captureSignature)return;captureSignature=signature;const list=$('captures');list.replaceChildren();
 for(const cap of captures){
  const item=document.createElement('article');item.className='capture-card';const stamp=new Date(cap.created*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
  let body=`<div class="capture-top"><strong>Replay · ${esc(stamp)}</strong><span class="state">${esc(cap.state==='ready'?'Choose clip length':cap.state.replace('_',' '))}</span></div>`;
  if(['ready','upload_error'].includes(cap.state))body+=`<label class="clip-name">Clip name<input class="clip-name-input" type="text" maxlength="96" value="${esc(clipNames.get(cap.id)??cap.title??'')}" placeholder="Name this moment"></label>`;
  if(['capturing','saving','compressing','uploading'].includes(cap.state)){const step=cap.state==='capturing'?1:cap.state==='uploading'?3:2;body+=`<p>${step===1?'Capturing replay…':step===2?'Preparing video…':'Uploading clip…'}</p><div class="progress-steps" aria-label="Step ${step} of 3">${[1,2,3].map(s=>`<span class="${s<=step?'done':''}"></span>`).join('')}</div>`}
  if(cap.state==='ready'){const picked=selections.get(cap.id)||Math.min(120,data.buffer_seconds);body+=`<p>Choose a clip length.${cap.excluded_seconds?` Recorder visit removed (${Math.ceil(cap.excluded_seconds)} sec).`:''}</p><div class="choices">${data.options.map(n=>`<button data-seconds="${n}" class="${picked===n?'selected':''}">${fmt(n)}</button>`).join('')}</div><div class="capture-bottom"><label class="custom">Custom length<input type="number" min="1" max="${data.buffer_seconds}" value="${picked}" aria-label="Clip length in seconds">sec</label><div class="actions"><button class="text-button discard">Discard</button><button class="primary save">Create share link ↗</button></div></div>`}
  if(cap.state==='error')body+=`<p class="capture-error">${esc(cap.error)}</p><div class="actions"><button class="text-button discard">Dismiss</button></div>`;
  if(cap.state==='upload_error')body+=`<p class="capture-error">${esc(cap.error)}</p><p>Your footage is still here. ${cap.retry_after?`Retrying automatically at ${esc(new Date(cap.retry_after*1000).toLocaleTimeString())}.`:"Retry when the connection is available."} You can download the clip now.</p><div class="actions"><button class="secondary retry">Retry upload</button>${cap.output?`<a class="secondary" href="/download?id=${encodeURIComponent(cap.id)}&token=${encodeURIComponent(token)}">Download clip</a>`:''}<button class="text-button discard">Discard</button></div>`;
  item.innerHTML=body;const input=item.querySelector('input[type="number"]');
  const nameInput=item.querySelector('.clip-name-input');if(nameInput)nameInput.oninput=()=>clipNames.set(cap.id,nameInput.value);
  if(input){
   item.querySelectorAll('[data-seconds]').forEach(button=>button.onclick=()=>{const n=Number(button.dataset.seconds);selections.set(cap.id,n);input.value=n;item.querySelectorAll('[data-seconds]').forEach(b=>b.classList.toggle('selected',Number(b.dataset.seconds)===n))});
   input.oninput=()=>{selections.set(cap.id,Number(input.value));item.querySelectorAll('[data-seconds]').forEach(b=>b.classList.toggle('selected',Number(b.dataset.seconds)===Number(input.value)))};
   item.querySelector('.save').onclick=async event=>{if(!input.reportValidity())return;const button=event.currentTarget;button.disabled=true;try{await api('share',{id:cap.id,seconds:Number(input.value),title:nameInput.value});await refresh()}catch(e){button.disabled=false;toast(e.message)}};
  }
  const discard=item.querySelector('.discard');if(discard)discard.onclick=async()=>{try{await api('discard',{id:cap.id});await refresh()}catch(e){toast(e.message)}};
  const retry=item.querySelector('.retry');if(retry)retry.onclick=async event=>{const button=event.currentTarget;button.disabled=true;try{await api('share',{id:cap.id,seconds:Math.min(cap.seconds||120,data.buffer_seconds),title:nameInput.value});await refresh()}catch(e){button.disabled=false;toast(e.message)}};
  list.appendChild(item);if(cap.id===focusId&&cap.state==='ready'){item.scrollIntoView({block:'center',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'});focusId=null}
 }
}
function render(data){
 $('badge').textContent=data.running?'Recorder is live':'Recorder is offline';$('status-dot').classList.toggle('live',data.running);$('capture').disabled=!data.running;
 const audio=data.audio==='default_output|default_input'?'System audio + microphone':data.audio==='default_output'?'System audio':data.audio==='default_input'?'Microphone':data.audio?'Audio on':'Audio off';$('audio-detail').textContent=audio;
 const wake=data.wake||{};$('audio-detail').textContent=audio+(wake.enabled?(wake.running?' · voice wake on':' · voice wake unavailable'):'');
 $('wake').checked=!!wake.enabled;
 if(wake.last_saved){if(lastWakeSaved===null)lastWakeSaved=wake.last_saved;else if(wake.last_saved>lastWakeSaved){lastWakeSaved=wake.last_saved;toast(`Serana saved a ${wake.seconds||120}-second clip. Its share link is in your library.`)}}
 $('recorder-detail').textContent=`Last ${fmt(data.buffer_seconds)} · ${data.fps||60} frames / second`;$('buffer-copy').textContent=`The last ${fmt(data.buffer_seconds)}. Older footage clears itself.`;$('usage').textContent=`${(data.buffer_bytes/1e9).toFixed(2)} GB / ${data.buffer_gb} GB`;
 const percentage=Math.min(100,data.buffer_bytes/(data.buffer_gb*1e9)*100);$('meter').style.width=percentage+'%';$('meter').parentElement.setAttribute('aria-valuenow',Math.round(percentage));
 $('details').textContent=`${data.fps||60} FPS recording · ${fmt(data.buffer_seconds)} rolling replay · ${data.buffer_gb} GB temporary storage budget. Unchosen clips expire after 15 minutes. Shared video files are removed locally after upload; links remain in your library.`;
 $('problem').textContent=data.error||'';$('problem').classList.toggle('hidden',!data.error);sharedLinks=data.links||[];renderLinks();renderCaptures(data);
}
async function refresh(){if(refreshing)return;refreshing=true;try{render(await api('status'))}catch(e){$('problem').textContent='Could not reach the recorder. '+e.message;$('problem').classList.remove('hidden');$('badge').textContent='Recorder disconnected';$('status-dot').classList.remove('live');$('capture').disabled=true}finally{refreshing=false}}
$('search').oninput=()=>renderLinks();$('copy-all').onclick=()=>copyLinks(sharedLinks.map(shareUrl).join('\n'));
$('capture').onclick=async event=>{const button=event.currentTarget;button.disabled=true;try{const result=await api('capture',{exclude_tail:Math.max(0,(performance.now()-recorderFocusedSince)/1000)+1});focusId=result.id;location.hash='clip='+result.id;await refresh();toast('Replay captured. Choose how much to keep.')}catch(e){toast(e.message);await refresh()}};
$('wake').onchange=async event=>{const box=event.currentTarget;box.disabled=true;try{await api('wake',{enabled:box.checked})}catch(e){toast(e.message)}box.disabled=false;await refresh()};
$('help').onclick=()=>$('help-dialog').showModal();document.querySelectorAll('dialog .close').forEach(button=>button.onclick=()=>button.closest('dialog').close());$('player-dialog').addEventListener('close',closePlayer);$('player-copy').onclick=()=>{if(playerLink)copyLinks(shareUrl(playerLink))};document.addEventListener('error',event=>{const video=event.target;if(video.id==='player'&&playerLink)toast('This video could not load. Try Open video.')},true);
document.querySelectorAll('[data-nav]').forEach(a=>a.onclick=()=>{document.querySelectorAll('[data-nav]').forEach(n=>n.classList.toggle('active',n===a))});document.querySelectorAll('dialog').forEach(dialog=>dialog.addEventListener('click',event=>{if(event.target===dialog){const r=dialog.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)dialog.close()}}));
refresh();setInterval(()=>{if(!document.hidden)refresh()},1500);document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh()});
