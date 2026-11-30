/* Connexion Resa Padel : téléphone (code WhatsApp) ou e-mail + mot de passe.
 *
 *   mountAuth(el, { onDone(user) })                 → choix Téléphone / E-mail
 *   mountAuth(el, { mode: 'link', onDone(user) })   → ajout d'un numéro au compte connecté
 *   mountAuth(el, { only: 'phone' | 'email' })      → une seule méthode
 *
 * user = { name, has_phone, phone, csrf }
 */
(function () {
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const WA = '<svg class="wa" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3a9 9 0 0 0-7.8 13.5L3 21l4.6-1.2A9 9 0 1 0 12 3z"/><path d="M8.8 8.4c.2-.5.5-.5.8-.5h.5c.2 0 .4 0 .6.5l.7 1.7c.1.2 0 .4-.1.6l-.5.6c-.1.1-.2.3 0 .5.5.9 1.4 1.8 2.4 2.3.2.1.4.1.5 0l.6-.7c.2-.2.4-.2.6-.1l1.6.8c.2.1.3.2.3.4 0 .9-.7 1.6-1.6 1.7-1.2.1-2.9-.4-4.6-2.1S8.3 10.8 8.5 9.6c0-.4.1-.8.3-1.2z"/></svg>';
  const MAIL = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m4 7 8 6 8-6"/></svg>';
  const PHONE = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="2.5" width="10" height="19" rx="2.5"/><path d="M11 18.5h2"/></svg>';

  const csrf = () => document.querySelector('meta[name=csrf]').content;
  function setCsrf(v) {
    document.querySelector('meta[name=csrf]').content = v;
    document.querySelectorAll('input[name=csrf]').forEach(i => { i.value = v; });
  }
  async function post(url, body) {
    try {
      const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF': csrf() }, body: JSON.stringify(body) });
      let j = {}; try { j = await r.json(); } catch (_) { j = { error: 'Erreur, recharge la page et réessaie.' }; }
      return { ok: r.ok, ...j };
    } catch (_) { return { ok: false, error: 'Connexion internet perdue, réessaie.' }; }
  }
  function busy(btn, on) { btn.classList.toggle('loading', on); btn.disabled = on; }
  function done(opts, r) { setCsrf(r.csrf); opts.onDone && opts.onDone(r); }

  /* ------------------------------------------------------------ code WhatsApp */
  function codeStep(root, opts, info, cfg) {
    const { onBack, verify, extraFields = '', submitLabel, resend } = cfg;
    let timer = null;
    root.innerHTML = `
      <form class="auth" novalidate>
        <p class="auth-sent">${WA}<span>Code envoyé sur WhatsApp au <b>${esc(info.phone)}</b>
          ${onBack ? '<button type="button" class="linkbtn" data-act="back">Modifier</button>' : ''}</span></p>
        ${info.dev_code ? `<p class="dev-code">Mode test, WhatsApp non configuré : code <b>${esc(info.dev_code)}</b></p>` : ''}
        <label class="field"><span>Code reçu</span>
          <input name="code" class="code-input" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="••••••" required></label>
        ${extraFields}
        <p class="auth-err" role="alert"></p>
        <button class="btn lime block" type="submit">${submitLabel}</button>
        <p class="fine"><button type="button" class="linkbtn" data-act="resend" disabled>Renvoyer le code</button></p>
      </form>`;
    const f = root.querySelector('form'), err = f.querySelector('.auth-err'), rs = f.querySelector('[data-act=resend]');
    setTimeout(() => f.code.focus(), 30);
    let wait = 45;
    const tick = () => { rs.textContent = wait > 0 ? `Renvoyer le code (${wait} s)` : 'Renvoyer le code'; rs.disabled = wait > 0; wait--; if (wait < -1) clearInterval(timer); };
    tick(); timer = setInterval(tick, 1000);
    f.code.addEventListener('input', () => {
      f.code.value = f.code.value.replace(/\D/g, '').slice(0, 6);
      if (f.code.value.length === 6 && !extraFields) f.requestSubmit();
    });
    f.querySelector('[data-act=back]')?.addEventListener('click', () => { clearInterval(timer); onBack(); });
    rs.addEventListener('click', async () => {
      const r = await resend();
      if (!r.ok) { err.textContent = r.error; return; }
      clearInterval(timer); codeStep(root, opts, r, cfg);
    });
    f.addEventListener('submit', async e => {
      e.preventDefault();
      const btn = f.querySelector('button[type=submit]'); busy(btn, true);
      const r = await verify(f);
      busy(btn, false);
      if (!r.ok) { err.textContent = r.error; if (r.need_name && !f.name) codeStep(root, opts, { ...info, new_user: true }, { ...cfg, submitLabel: 'Créer mon compte', extraFields: nameField() }); return; }
      clearInterval(timer); done(opts, r);
    });
  }
  const nameField = () => `<label class="field"><span>Prénom et nom</span><input name="name" autocomplete="name" maxlength="100" placeholder="Alex Martin" required></label>`;

  /* ------------------------------------------------------------ téléphone */
  function phoneFlow(root, opts, phone = '', errMsg = '') {
    const link = opts.mode === 'link';
    root.innerHTML = `
      <form class="auth" novalidate>
        <label class="field"><span>${link ? 'Ton numéro de téléphone' : 'Ton numéro WhatsApp'}</span>
          <input name="phone" type="tel" inputmode="tel" autocomplete="tel" placeholder="06 12 34 56 78" value="${esc(phone)}" required></label>
        <p class="auth-err" role="alert">${esc(errMsg)}</p>
        <button class="btn wa-btn block" type="submit">${WA} ${link ? 'Vérifier par WhatsApp' : 'Recevoir mon code sur WhatsApp'}</button>
        <p class="fine">${link ? 'On t\'envoie un code sur WhatsApp pour confirmer que c\'est bien ton numéro.' : 'Pas de mot de passe : on t\'envoie un code à 6 chiffres sur WhatsApp.'}</p>
      </form>`;
    const f = root.querySelector('form');
    if (opts.autofocus !== false) setTimeout(() => f.phone.focus(), 30);
    f.addEventListener('submit', async e => {
      e.preventDefault();
      phone = f.phone.value.trim();
      const btn = f.querySelector('button'); busy(btn, true);
      const r = await post('/api/auth/send', { phone });
      busy(btn, false);
      if (!r.ok) { f.querySelector('.auth-err').textContent = r.error; return; }
      const cfg = {
        onBack: () => phoneFlow(root, opts, phone),
        resend: () => post('/api/auth/send', { phone }),
        submitLabel: link ? 'Valider mon numéro' : (r.new_user ? 'Créer mon compte' : 'Me connecter'),
        extraFields: !link && r.new_user ? nameField() : '',
        verify: f2 => post('/api/auth/verify', { phone, code: f2.code.value, name: f2.name ? f2.name.value : '', link }),
      };
      codeStep(root, opts, r, cfg);
    });
  }

  /* ------------------------------------------------------------ e-mail */
  function emailFlow(root, opts, view = 'login', email = '') {
    const reg = view === 'register';
    root.innerHTML = `
      <form class="auth" novalidate>
        ${reg ? nameField() : ''}
        <label class="field"><span>E-mail</span><input name="email" type="email" autocomplete="email" placeholder="alex@mail.com" value="${esc(email)}" required></label>
        <label class="field"><span>Mot de passe${reg ? ' <em>8 caractères minimum</em>' : ''}</span>
          <span class="pw-wrap"><input name="password" type="password" autocomplete="${reg ? 'new-password' : 'current-password'}" minlength="${reg ? 8 : 1}" required>
          <button type="button" class="pw-eye" aria-label="Afficher le mot de passe">👁</button></span></label>
        <p class="auth-err" role="alert"></p>
        <button class="btn lime block" type="submit">${reg ? 'Créer mon compte' : 'Me connecter'}</button>
        <p class="auth-links">
          ${reg ? 'Déjà un compte ? <button type="button" class="linkbtn" data-go="login">Me connecter</button>'
                : 'Pas encore de compte ? <button type="button" class="linkbtn" data-go="register">Créer un compte</button>'}
          ${reg ? '' : '<br><button type="button" class="linkbtn muted-link" data-go="forgot">Mot de passe oublié ?</button>'}
        </p>
      </form>`;
    const f = root.querySelector('form'), err = f.querySelector('.auth-err');
    if (opts.autofocus !== false) setTimeout(() => (f.name || f.email).focus(), 30);
    f.querySelector('.pw-eye').addEventListener('click', () => { f.password.type = f.password.type === 'password' ? 'text' : 'password'; });
    f.querySelectorAll('[data-go]').forEach(b => b.addEventListener('click', () => {
      const go = b.dataset.go; go === 'forgot' ? forgotFlow(root, opts, f.email.value) : emailFlow(root, opts, go, f.email.value);
    }));
    f.addEventListener('submit', async e => {
      e.preventDefault();
      const btn = f.querySelector('button[type=submit]'); busy(btn, true);
      const r = await post(reg ? '/api/auth/register' : '/api/auth/login',
        { email: f.email.value, password: f.password.value, name: f.name ? f.name.value : '' });
      busy(btn, false);
      if (!r.ok) { err.textContent = r.error; return; }
      done(opts, r);
    });
  }

  function forgotFlow(root, opts, email = '') {
    root.innerHTML = `
      <form class="auth" novalidate>
        <p class="auth-intro">Entre l'e-mail de ton compte : on envoie un code sur WhatsApp au numéro associé.</p>
        <label class="field"><span>E-mail</span><input name="email" type="email" autocomplete="email" value="${esc(email)}" required></label>
        <p class="auth-err" role="alert"></p>
        <button class="btn wa-btn block" type="submit">${WA} Recevoir un code</button>
        <p class="auth-links"><button type="button" class="linkbtn" data-go="login">← Retour</button></p>
      </form>`;
    const f = root.querySelector('form');
    setTimeout(() => f.email.focus(), 30);
    f.querySelector('[data-go]').addEventListener('click', () => emailFlow(root, opts, 'login', f.email.value));
    f.addEventListener('submit', async e => {
      e.preventDefault();
      email = f.email.value;
      const btn = f.querySelector('button[type=submit]'); busy(btn, true);
      const r = await post('/api/auth/reset/send', { email });
      busy(btn, false);
      if (!r.ok) { f.querySelector('.auth-err').textContent = r.error; return; }
      codeStep(root, opts, r, {
        onBack: () => forgotFlow(root, opts, email),
        resend: () => post('/api/auth/reset/send', { email }),
        submitLabel: 'Changer mon mot de passe',
        extraFields: `<label class="field"><span>Nouveau mot de passe <em>8 caractères minimum</em></span>
          <input name="password" type="password" autocomplete="new-password" minlength="8" required></label>`,
        verify: f2 => post('/api/auth/reset/verify', { email, code: f2.code.value, password: f2.password.value }),
      });
    });
  }

  /* ------------------------------------------------------------ point d'entrée */
  window.mountAuth = function (root, opts = {}) {
    if (opts.mode === 'link' || opts.only === 'phone') return phoneFlow(root, opts);
    if (opts.only === 'email') return emailFlow(root, opts);
    root.innerHTML = `
      <div class="auth-tabs" role="tablist">
        <button type="button" role="tab" class="active" data-m="phone">${PHONE} Téléphone</button>
        <button type="button" role="tab" data-m="email">${MAIL} E-mail</button>
      </div>
      <div class="auth-body"></div>`;
    const body = root.querySelector('.auth-body'), tabs = root.querySelectorAll('.auth-tabs button');
    const show = m => {
      tabs.forEach(t => { const on = t.dataset.m === m; t.classList.toggle('active', on); t.setAttribute('aria-selected', on); });
      (m === 'email' ? emailFlow : phoneFlow)(body, opts);
      try { localStorage.setItem('rp-auth', m); } catch (_) {}
    };
    tabs.forEach(t => t.addEventListener('click', () => show(t.dataset.m)));
    let pref = 'phone'; try { pref = localStorage.getItem('rp-auth') || 'phone'; } catch (_) {}
    show(pref);
  };
})();
