/* Helpers communs pour les cartes de clubs */
const clubInitials = n => n.replace(/^(le|la|les|l')\s+/i, '').split(/[\s\-']+/).filter(w => /^[\p{L}\d]/u.test(w)).slice(0, 2).map(w => w[0]).join('').toUpperCase();
const clubHue = s => [...s].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 360, 7);
/* Cartes rendues côté serveur : <a class="club-card" data-hue="id"> avec .club-avatar vide */
function decorateClubCards(root) {
  root.querySelectorAll('.club-card[data-hue]').forEach(a => {
    a.style.setProperty('--h', clubHue(a.dataset.hue));
    const av = a.querySelector('.club-avatar');
    if (av && !av.textContent.trim()) av.textContent = clubInitials(a.querySelector('strong').textContent);
  });
}
