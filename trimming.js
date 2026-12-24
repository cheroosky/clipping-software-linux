// Editing always creates a new library entry; the source remains untouched.
const trimVideo = $('player');
let trimPreview = false;
const trimEditor = document.createElement('section');
trimEditor.className = 'trim-editor';
trimEditor.innerHTML = `<div class="trim-heading"><strong>Cut this clip</strong><span id="trim-duration" role="status">Load the video to select a range.</span></div>
 <div class="trim-fields">
 <label>Start <input id="trim-start" type="number" min="0" step="0.1" value="0" aria-label="Start time in seconds"><span>seconds</span><input id="trim-start-range" type="range" min="0" step="0.1" value="0" aria-label="Start position"><button id="trim-mark-start" class="text-button">Use playhead</button></label>
 <label>End <input id="trim-end" type="number" min="0" step="0.1" value="0" aria-label="End time in seconds"><span>seconds</span><input id="trim-end-range" type="range" min="0" step="0.1" value="0" aria-label="End position"><button id="trim-mark-end" class="text-button">Use playhead</button></label>
 </div><div class="trim-actions"><button id="trim-preview" class="secondary">Preview selection</button><button id="trim-create" class="primary">Create shareable clip ↗</button></div>
 <p id="trim-message" role="status">Creates a new clip and link. Your original stays in the library.</p>`;
$('player-dialog').insertBefore(trimEditor, $('player-dialog').querySelector('.dialog-footer'));

function trimBounds() {
 const start = Number($('trim-start').value), end = Number($('trim-end').value);
 const valid = $('trim-start').value !== '' && $('trim-end').value !== '' && Number.isFinite(trimVideo.duration) && start >= 0 && end <= Math.min(3600, trimVideo.duration) + .001 && end - start >= .099;
 return {start, end, valid};
}
function updateTrim() {
 const {start, end, valid} = trimBounds();
 $('trim-start-range').value = start; $('trim-end-range').value = end;
 $('trim-duration').textContent = valid ? `${(end - start).toFixed(1)} seconds selected` : 'Choose an end after the start, within the video.';
 $('trim-preview').disabled = !valid; $('trim-create').disabled = !valid;
}
function resetTrim() {
 trimPreview = false;
 const duration = Number.isFinite(trimVideo.duration) ? Math.min(3600, trimVideo.duration) : 0;
 for (const id of ['trim-start', 'trim-end', 'trim-start-range', 'trim-end-range']) $(id).max = duration;
 $('trim-start').value = '0'; $('trim-end').value = String(Math.floor(duration * 10) / 10);
 $('trim-message').textContent = 'Creates a new clip and link. Your original stays in the library.';
 updateTrim();
}
trimVideo.addEventListener('loadedmetadata', resetTrim);
trimVideo.addEventListener('emptied', resetTrim);
for (const edge of ['start', 'end']) {
 $('trim-' + edge).oninput = () => { trimPreview = false; updateTrim(); };
 $('trim-' + edge + '-range').oninput = event => {
  trimPreview = false; $('trim-' + edge).value = event.target.value;
  trimVideo.currentTime = Number(event.target.value); trimVideo.pause(); updateTrim();
 };
 $('trim-mark-' + edge).onclick = () => {
  trimPreview = false; $('trim-' + edge).value = (Math.floor(trimVideo.currentTime * 10) / 10).toFixed(1); updateTrim();
 };
}
$('trim-preview').onclick = () => {
 const {start, valid} = trimBounds(); if (!valid) return;
 trimVideo.currentTime = start; trimPreview = true;
 trimVideo.play().catch(() => { trimPreview = false; });
};
trimVideo.addEventListener('timeupdate', () => {
 if (trimPreview && trimVideo.currentTime >= Number($('trim-end').value)) {
  trimVideo.pause(); trimPreview = false;
 }
});
$('trim-create').onclick = async () => {
 const {start, end, valid} = trimBounds(), source = playerLink;
 if (!source || !valid) return;
 $('trim-create').disabled = true; trimVideo.pause(); trimPreview = false;
 try {
  const result = await api('trim', {id: source.id, start, end});
  focusId = result.id;
  if (playerLink?.id === source.id) $('player-dialog').close();
  await refresh();
  $('pending-section').scrollIntoView({block: 'center', behavior: 'smooth'});
  toast('Preparing your cut. Its new share link will appear in the library.');
 } catch (error) { $('trim-message').textContent = error.message; updateTrim(); }
};
resetTrim();
