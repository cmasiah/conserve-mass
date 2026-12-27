// The "Ask the Orchard" pop-up on the Blueprints step (partials/build/orchard_ask.html):
// Change shows the character list, typing in the box narrows it, and picking one puts it on
// the "Ask as" line. Delegated, so it still works after the page swaps its content in place.
(() => {
  const pick = () => document.getElementById('ask-pick');
  document.addEventListener('click', e => {
    const b = e.target.closest && e.target.closest('[data-ask-change]');
    if (!b || !pick()) return;
    pick().hidden = !pick().hidden;
    b.setAttribute('aria-expanded', String(!pick().hidden));
    const find = pick().querySelector('[data-ask-find]');
    if (find && !pick().hidden) find.focus();
  });
  document.addEventListener('input', e => {
    if (!e.target.matches || !e.target.matches('[data-ask-find]')) return;
    const q = e.target.value.trim().toLowerCase();
    pick().querySelectorAll('.bw-ask-c').forEach(l => { l.hidden = !!q && !l.textContent.toLowerCase().includes(q); });
  });
  document.addEventListener('change', e => {
    if (!e.target.matches || !e.target.matches('#ask-pick input[name="character_id"]')) return;
    const who = document.getElementById('ask-who');
    if (!who) return;
    const img = new Image(28, 28);
    img.src = '/img/characters/' + encodeURIComponent(e.target.value) + '/portrait?size=64';
    img.alt = '';
    const name = document.createElement('b');
    name.textContent = e.target.dataset.name || '';
    who.replaceChildren(img, name);
    const to = document.getElementById('ask-to');          // empty means "to the character asking": say who that is
    if (to) to.placeholder = e.target.dataset.name || '';
  });
})();
