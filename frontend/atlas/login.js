const form = document.querySelector('#auth-form');
const email = document.querySelector('#auth-email');
const password = document.querySelector('#auth-password');
const signIn = document.querySelector('#sign-in-mode');
const register = document.querySelector('#register-mode');
const submit = document.querySelector('#auth-submit');
const title = document.querySelector('#auth-title');
const accountNote = document.querySelector('#auth-account-note');
const error = document.querySelector('#auth-error');
const status = document.querySelector('#auth-status');

const researchViews = new Set(['/', '/outlook', '/satellite-replay', '/architecture']);
const accountViews = new Map([
  ['outlook_viewer', '/outlook-view'],
  ['technical_administrator', '/manage-users'],
  ['unassigned', '/access-pending'],
]);
const destinations = new Set([...researchViews, ...accountViews.values()]);
const requested = atlasLocation(new URLSearchParams(location.search).get('next'));
const next = requested ? requested.pathname + requested.search : '/';
const researchDestination = requested && researchViews.has(requested.pathname) ? next : '/';
let creatingAccount = false;
let ready = false;

function atlasLocation(value) {
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) return null;
  try {
    const url = new URL(value, location.origin);
    return url.origin === location.origin && !url.hash && destinations.has(url.pathname) ? url : null;
  } catch {
    return null;
  }
}

function showError(message) {
  error.textContent = message;
  error.hidden = !message;
}

function setMode(createAccount) {
  creatingAccount = createAccount;
  signIn.setAttribute('aria-pressed', String(!createAccount));
  register.setAttribute('aria-pressed', String(createAccount));
  title.textContent = createAccount ? 'Create your Atlas account' : 'Sign in to Atlas';
  accountNote.hidden = !createAccount;
  submit.textContent = createAccount ? 'Create account' : 'Sign in';
  password.autocomplete = createAccount ? 'new-password' : 'current-password';
  password.value = '';
  showError('');
}

function setBusy(busy) {
  form.setAttribute('aria-busy', String(busy));
  for (const control of [signIn, register, email, password, submit]) {
    control.disabled = busy;
  }
  if (busy) {
    submit.textContent = creatingAccount ? 'Creating account…' : 'Signing in…';
  } else {
    submit.textContent = creatingAccount ? 'Create account' : 'Sign in';
  }
}

signIn.addEventListener('click', () => {
  if (creatingAccount) setMode(false);
});
register.addEventListener('click', () => {
  if (!creatingAccount) setMode(true);
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (!ready || submit.disabled) return;
  showError('');
  const input = {email: email.value, password: password.value, next};
  setBusy(true);
  try {
    const path = creatingAccount ? '/api/auth/register' : '/api/auth/login';
    const response = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(input),
    });
    const result = await response.json();
    if (!response.ok || result.authenticated !== true) {
      showError(result.error || 'Atlas could not complete sign-in. Try again.');
      setBusy(false);
      return;
    }
    const destination = atlasLocation(result.destination);
    if (!destination) throw new Error('Invalid Atlas destination');
    location.replace(destination.pathname + destination.search);
  } catch {
    showError('Atlas could not complete sign-in. Try again.');
    setBusy(false);
  }
});

async function loadSignInStatus() {
  try {
    const response = await fetch('/api/auth/status');
    if (!response.ok) throw new Error('Sign-in status unavailable');
    const account = await response.json();
    if (account.enabled === false) {
      location.replace(researchDestination);
      return;
    }
    if (account.authenticated === true) {
      const destination = account.role === 'analyst' ? researchDestination : accountViews.get(account.role);
      if (!destination) throw new Error('Unknown Atlas role');
      location.replace(destination);
      return;
    }
    if (account.enabled !== true) throw new Error('Sign-in status unavailable');
    ready = true;
    setBusy(false);
    status.hidden = true;
  } catch {
    status.textContent = 'Sign-in is unavailable right now. Reload the page to try again.';
  }
}

loadSignInStatus();
