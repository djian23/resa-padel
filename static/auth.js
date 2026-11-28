/* Connexion par code WhatsApp. Usage : mountAuth(element, { onDone(user) {...} }) */
(function () {
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const WA = '<svg class="wa" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3a9 9 0 0 0-7.8 13.5L3 21l4.6-1.2A9 9 0 1 0 12 3z"/><path d="M8.8 8.4c.2-.5.5-.5.8-.5h.5c.2 0 .4 0 .6.5l.7 1.7c.1.2 0 .4-.1.6l-.5.6c-.1.1-.2.3 0 .5.5.9 1.4 1.8 2.4 2.3.2.1.4.1.5 0l.6-.7c.2-.2.4-.2.6-.1l1.6.8c.2.1.3.2.3.4 0 .9-.7 1.6-1.6 1.7-1.2.1-2.9-.4-4.6-2.1S8.3 10.8 8.5 9.6c0-.4.1-.8.3-1.2z"/></svg>';

  function csrf() { return document.querySelector('meta[name=csrf]').content; }
  function setCsrf(v) {
    document.querySelector('meta[name=csrf]').content = v;
    document.querySelectorAll('input[name=csrf]').forEach(i => { i.value = v; });
  }
  async function post(url, body) {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF': csrf() }, body: JSON.stringify(body) });
    let j = {}; try { j = await r.json(); } catch (_) { j = { error: 'Erreur réseau, réessaie.' }; }
    return { ok: r.ok, ...j };
  }

  window.mountAuth = function (root, opts = {}) {
    let phone = '', timer = null;
    const view = html => { root.innerHTML = html; };

    function stepPhone(err) {
      view(`
        <form class="auth" novalidate>
          <label class="field"><span>Ton numéro WhatsApp</span>
            <input name="phone" type="tel" inputmode="tel" autocomplete="tel" placeholder="06 12 34 56 78" value="${esc(phone)}" required></label>
          <p class="auth-err" role="alert">${esc(err || '')}</p>
          <button class="btn wa-btn block" type="submit">${WA} Recevoir mon code sur WhatsApp</button>
          <p class="fine">Pas de mot de passe : on t'envoie un code à 6 chiffres sur WhatsApp.</p>
        </form>`);
      const f = root.querySelector('form');
      if (opts.autofocus !== false) setTimeout(() => f.phone.focus(), 30);
      f.addEventListener('submit', async e => {
        e.preventDefault();
        phone = f.phone.value.trim();
        const btn = f.querySelector('button'); btn.classList.add('loading'); btn.disabled = true;
        const r = await post('/api/auth/send', { phone });
        if (!r.ok) { btn.classList.remove('loading'); btn.disabled = false; f.querySelector('.auth-err').textContent = r.error; return; }
        stepCode(r);
      });
    }

    function stepCode(info, err) {
      view(`
        <form class="auth" novalidate>
          <p class="auth-sent">${WA}<span>Code envoyé sur WhatsApp au <b>${esc(info.phone)}</b>
            <button type="button" class="linkbtn" data-act="change">Modifier</button></span></p>
          ${info.dev_code ? `<p class="dev-code">Mode test, WhatsApp non configuré : code <b>${esc(info.dev_code)}</b></p>` : ''}
          <label class="field"><span>Code reçu</span>
            <input name="code" class="code-input" inputmode="numeric" autocomplete="one-time-code" maxlength="6" pattern="[0-9]{6}" placeholder="••••••" required></label>
          ${info.new_user ? `<label class="field"><span>Prénom et nom</span>
            <input name="name" autocomplete="name" maxlength="100" placeholder="Alex Martin" required></label>` : ''}
          <p class="auth-err" role="alert">${esc(err || '')}</p>
          <button class="btn lime block" type="submit">${info.new_user ? 'Créer mon compte' : 'Me connecter'}</button>
          <p class="fine"><button type="button" class="linkbtn" data-act="resend" disabled>Renvoyer le code</button></p>
        </form>`);
      const f = root.querySelector('form'), resend = f.querySelector('[data-act=resend]');
      setTimeout(() => f.code.focus(), 30);
      let wait = 45; clearInterval(timer);
      const tick = () => { resend.textContent = wait > 0 ? `Renvoyer le code (${wait} s)` : 'Renvoyer le code'; resend.disabled = wait > 0; wait--; };
      tick(); timer = setInterval(() => { tick(); if (wait < 0) clearInterval(timer); }, 1000);
      f.code.addEventListener('input', () => {
        f.code.value = f.code.value.replace(/\D/g, '').slice(0, 6);
        if (f.code.value.length === 6 && !f.name) f.requestSubmit();
      });
      f.querySelector('[data-act=change]').addEventListener('click', () => { clearInterval(timer); stepPhone(); });
      resend.addEventListener('click', async () => {
        const r = await post('/api/auth/send', { phone });
        if (!r.ok) { f.querySelector('.auth-err').textContent = r.error; return; }
        stepCode(r);
      });
      f.addEventListener('submit', async e => {
        e.preventDefault();
        const btn = f.querySelector('button[type=submit]'); btn.classList.add('loading'); btn.disabled = true;
        const r = await post('/api/auth/verify', { phone, code: f.code.value, name: f.name ? f.name.value : '' });
        btn.classList.remove('loading'); btn.disabled = false;
        if (!r.ok) {
          f.querySelector('.auth-err').textContent = r.error;
          if (r.need_name && !f.name) stepCode({ ...info, new_user: true }, r.error);
          return;
        }
        clearInterval(timer);
        setCsrf(r.csrf);
        opts.onDone && opts.onDone(r);
      });
    }

    stepPhone();
    return { reset: () => stepPhone() };
  };
})();
