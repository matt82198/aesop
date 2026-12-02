import { canonicalRequest, challengeBytes, exactRecord } from './request.mjs';

function site(origin) {
  const url = new URL(origin);
  if (url.protocol !== 'https:' || url.origin !== origin) throw new Error('Open the operator page at its trusted HTTPS origin.');
  return url;
}

function encode(value) {
  const bytes = new Uint8Array(value);
  if (!bytes.length) throw new Error('The authenticator returned an empty field.');
  return btoa(Array.from(bytes, b => String.fromCharCode(b)).join('')).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function decode(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]+$/.test(value)) throw new Error('The public pin has invalid binary data.');
  const bytes = Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
  if (encode(bytes) !== value) throw new Error('The public pin has noncanonical binary data.');
  return bytes;
}

function operatorName(name) {
  if (typeof name !== 'string' || !name.length || name.length > 128 || name.trim() !== name || /[^\x20-\x7e]/u.test(name)) {
    throw new Error('Use 1 to 128 printable ASCII characters for the operator ID, with no surrounding spaces.');
  }
  return name;
}

function current(request, env) {
  const now = env.now();
  if (now < request.issuedAt || now >= request.expiresAt) throw new Error('This request is not current or has expired.');
}

async function validatePin(input, env) {
  const pin = exactRecord(input, ['principal', 'origin', 'rpId', 'credentialId', 'publicKeySpki']);
  const url = site(env.origin);
  if (!pin || pin.origin !== url.origin || pin.rpId !== url.hostname) throw new Error('The public pin belongs to a different site.');
  operatorName(pin.principal);
  decode(pin.credentialId);
  await crypto.subtle.importKey('spki', decode(pin.publicKeySpki), { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify']);
  return Object.freeze({ principal: pin.principal, origin: pin.origin, rpId: pin.rpId,
    credentialId: pin.credentialId, publicKeySpki: pin.publicKeySpki });
}

export async function enroll(name, env) {
  const url = site(env.origin);
  const principal = operatorName(name);
  const credential = await env.credentials.create({ signal: env.signal, publicKey: {
    challenge: crypto.getRandomValues(new Uint8Array(32)), rp: { id: url.hostname, name: 'Aesop peer approvals' },
    user: { id: crypto.getRandomValues(new Uint8Array(32)), name: principal, displayName: principal },
    pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
    authenticatorSelection: { userVerification: 'required' }, attestation: 'none',
  } });
  if (credential?.type !== 'public-key' || credential.response.getPublicKeyAlgorithm?.() !== -7) {
    throw new Error('Enrollment requires an ES256 passkey.');
  }
  return validatePin({ principal, origin: url.origin, rpId: url.hostname, credentialId: encode(credential.rawId),
    publicKeySpki: encode(credential.response.getPublicKey?.()) }, env);
}

export async function prepare(pin, input, env) {
  const reviewedPin = await validatePin(pin, env);
  const request = Object.freeze(JSON.parse(canonicalRequest(input)));
  current(request, env);
  return Object.freeze({ pin: reviewedPin, request });
}

export async function approve(review, env) {
  const { request, pin } = review;
  const url = site(env.origin);
  if (pin.origin !== url.origin || pin.rpId !== url.hostname) throw new Error('The public pin belongs to a different site.');
  const challenge = await challengeBytes(request);
  current(request, env);
  const credential = await env.credentials.get({ signal: env.signal, publicKey: { challenge, rpId: pin.rpId,
    allowCredentials: [{ type: 'public-key', id: decode(pin.credentialId) }], userVerification: 'required' } });
  current(request, env);
  if (credential?.type !== 'public-key' || encode(credential.rawId) !== pin.credentialId) {
    throw new Error('The authenticator returned a different credential.');
  }
  const { clientDataJSON, authenticatorData, signature } = credential.response;
  return { request, credentialId: pin.credentialId, clientDataJSON: encode(clientDataJSON),
    authenticatorData: encode(authenticatorData), signature: encode(signature) };
}

export function requestFromFragment(fragment) {
  if (!fragment) return null;
  const prefix = '#request=';
  if (!fragment.startsWith(prefix) || fragment.length > prefix.length + 12288) {
    throw new Error('This request link is invalid.');
  }
  try {
    const json = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(decode(fragment.slice(prefix.length)));
    const request = JSON.parse(json);
    if (canonicalRequest(request) !== json) throw new Error();
    return Object.freeze(request);
  } catch {
    throw new Error('This request link does not contain a canonical approval request.');
  }
}

function mount() {
  const byId = id => document.getElementById(id);
  const status = byId('status');
  const labels = { version: 'Format version', id: 'Request ID', issuedAt: 'Issued', expiresAt: 'Expires',
    executor: 'Executor', action: 'Action', target: 'Target', revision: 'Revision', instruction: 'Instruction', source: 'Source' };
  let controller = new AbortController();
  const storageKey = 'aesop.approval.public-pin.v1';
  let availablePin;
  let linkedRequest;
  let reviewFragment;
  let review;
  let output;
  let filename;
  function reset() {
    controller.abort();
    controller = new AbortController();
    review = output = reviewFragment = undefined;
    byId('review').hidden = byId('output').hidden = true;
    byId('scope').replaceChildren();
    status.textContent = '';
  }
  const env = () => ({ origin: location.origin, credentials: navigator.credentials, signal: controller.signal,
    now: () => Math.floor(Date.now() / 1000) });
  function publish(value, name, label) {
    output = JSON.stringify(value, null, 2) + '\n';
    filename = name;
    byId('output-label').textContent = label;
    byId('output').hidden = false;
  }
  function row(label, value) {
    const term = document.createElement('dt');
    const detail = document.createElement('dd');
    term.textContent = label;
    detail.textContent = value;
    byId('scope').append(term, detail);
  }
  async function file(id) {
    const input = byId(id).files[0];
    if (!input) throw new Error('Choose a file for ' + byId(id).labels[0].textContent + '.');
    if (input.size > 65536) throw new Error('Choose a JSON file smaller than 64 KiB.');
    try { return JSON.parse(await input.text()); } catch { throw new Error('Choose a valid JSON file for ' + byId(id).labels[0].textContent + '.'); }
  }
  function run(id, fn) {
    byId(id).addEventListener('click', async () => {
      const button = byId(id);
      const signal = controller.signal;
      button.disabled = true;
      try { await fn(signal); }
      catch (error) { if (!signal.aborted) status.textContent = error.name === 'NotAllowedError' ? 'Passkey verification was cancelled or unavailable.' : error.message; }
      finally { button.disabled = false; }
    });
  }
  byId('site').textContent = location.origin;
  if (!window.isSecureContext || location.protocol !== 'https:' || window.top !== window || !window.PublicKeyCredential) {
    status.textContent = 'Open this page directly on its trusted HTTPS site in a passkey-enabled browser.';
    return;
  }
  for (const id of ['pin', 'request', 'principal']) byId(id).addEventListener('input', reset);
  for (const id of ['enroll', 'preview', 'forget']) byId(id).addEventListener('click', reset);
  byId('enroll').disabled = byId('preview').disabled = byId('remember').disabled = false;

  const selectPin = () => byId('pin').files[0] ? file('pin') : availablePin;
  function showPin(pin, saved) {
    availablePin = pin;
    byId('pin-status').textContent = pin ? (saved ? 'Saved operator: ' : 'Enrolled operator: ') + pin.principal :
      'Choose your reviewed public pin to identify the operator.';
  }
  run('remember', async signal => {
    const input = await selectPin();
    if (!input) throw new Error('Enroll or choose a reviewed public pin first.');
    const pin = await validatePin(input, env());
    if (signal.aborted) return;
    localStorage.setItem(storageKey, JSON.stringify(pin));
    showPin(pin, true);
    byId('forget').hidden = false;
    status.textContent = 'Public pin saved for this site.';
  });
  run('forget', async () => {
    localStorage.removeItem(storageKey);
    byId('pin').value = '';
    showPin(null, false);
    byId('forget').hidden = true;
    status.textContent = 'Saved public pin removed.';
  });
  run('enroll', async signal => {
    const pin = await enroll(byId('principal').value, env());
    if (signal.aborted) return;
    byId('pin').value = '';
    showPin(pin, false);
    publish(pin, 'aesop-public-pin.json', 'Public pin ready');
  });
  async function preview(signal, focus) {
    const fromFile = Boolean(byId('request').files[0]);
    const fragment = fromFile ? undefined : location.hash;
    const [pin, request] = await Promise.all([selectPin(), fromFile ? file('request') : linkedRequest]);
    if (!pin) throw new Error('Choose a reviewed public pin first.');
    if (!request) throw new Error('Open a request link or choose a request file.');
    if (signal.aborted) return;
    const prepared = await prepare(pin, request, env());
    if (signal.aborted) return;
    review = prepared;
    reviewFragment = fragment;
    row('Operator', review.pin.principal);
    for (const field of ['action', 'target', 'revision', 'executor', 'instruction', 'source', 'id', 'issuedAt', 'expiresAt', 'version']) {
      const value = review.request[field];
      const display = field === 'issuedAt' || field === 'expiresAt' ? new Date(value * 1000).toISOString() + ' (' + value + ')' : value;
      row(labels[field], String(display));
    }
    byId('review').hidden = false;
    if (focus) byId('approve').focus();
  }
  run('preview', signal => preview(signal, true));

  async function openLink() {
    reset();
    const signal = controller.signal;
    linkedRequest = null;
    byId('link-status').hidden = true;
    try {
      linkedRequest = requestFromFragment(location.hash);
      if (!linkedRequest) return;
      byId('request').value = '';
      byId('link-status').textContent = 'Request opened from a link. Choosing a file replaces it.';
      byId('link-status').hidden = false;
      if (availablePin || byId('pin').files[0]) await preview(signal, false);
    } catch (error) { if (!signal.aborted) status.textContent = error.message; }
  }
  async function restore() {
    const signal = controller.signal;
    try {
      const saved = localStorage.getItem(storageKey);
      if (saved) {
        const pin = await validatePin(JSON.parse(saved), env());
        if (signal.aborted) return;
        showPin(pin, true);
        byId('forget').hidden = false;
      }
    } catch { /* File-based review remains available when storage is inaccessible. */ }
    if (!signal.aborted) await openLink();
  }
  window.addEventListener('hashchange', openLink);
  void restore();
  run('approve', async signal => {
    if (!review) return;
    if (reviewFragment !== undefined && reviewFragment !== location.hash) { await openLink(); return; }
    const receipt = await approve(review, env());
    if (signal.aborted || (reviewFragment !== undefined && reviewFragment !== location.hash)) return;
    byId('review').hidden = true;
    review = undefined;
    publish(receipt, 'aesop-approval-receipt.json', 'Approval receipt ready');
  });
  byId('download').addEventListener('click', () => {
    if (!output) return;
    const url = URL.createObjectURL(new Blob([output], { type: 'application/json' }));
    const anchor = document.createElement('a');
    anchor.href = url; anchor.download = filename; anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  run('copy', async signal => {
    if (!output) return;
    await navigator.clipboard.writeText(output);
    if (!signal.aborted) status.textContent = 'Copied to clipboard.';
  });
}

if (typeof document !== 'undefined') mount();
