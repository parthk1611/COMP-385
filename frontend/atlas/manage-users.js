const roles = new Map([
  ['analyst', 'Analyst'],
  ['outlook_viewer', 'Outlook Viewer'],
  ['technical_administrator', 'Technical Administrator'],
  ['unassigned', 'No role'],
]);

const list = document.querySelector('#users-list');
const panel = document.querySelector('#users-panel');
const status = document.querySelector('#users-status');
const retry = document.querySelector('#users-retry');
const filter = document.querySelector('#users-query');
const filterStatus = document.querySelector('#users-filter-status');
let accountRows = [];

async function requestJSON(path, options) {
  const response = await fetch(path, options);
  if (response.status === 401) {
    location.replace('/login?next=%2Fmanage-users');
  }

  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload) {
    const forbidden = response.status === 403;
    const fallback = forbidden ? 'Only Technical Administrators can manage user roles.' :
      'Atlas could not complete the request. Try again.';
    const message = typeof payload?.error === 'string' && payload.error;
    const error = new Error(message || fallback);
    error.forbidden = forbidden;
    throw error;
  }
  return payload;
}

function updateFilter() {
  const query = filter.value.trim().toLowerCase();
  let visible = 0;
  for (const account of accountRows) {
    const matches = account.email.toLowerCase().includes(query);
    account.row.hidden = !matches;
    if (matches) visible += 1;
  }
  filterStatus.textContent = visible === 0 ? 'No accounts match that email.' : '';
}

function editableRole(account) {
  const form = document.createElement('form');
  form.className = 'users-role-form';
  const select = document.createElement('select');
  select.setAttribute('aria-label', 'Role for ' + account.email);
  for (const [value, label] of roles) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = label;
    select.append(option);
  }
  let savedRole = account.role;
  select.value = savedRole;

  const save = document.createElement('button');
  save.type = 'submit';
  save.textContent = 'Save';
  save.setAttribute('aria-label', 'Save role for ' + account.email);
  save.disabled = true;

  const feedback = document.createElement('p');
  feedback.className = 'users-feedback';
  feedback.setAttribute('role', 'status');
  feedback.setAttribute('aria-atomic', 'true');

  select.addEventListener('change', () => {
    save.disabled = select.value === savedRole;
    feedback.textContent = '';
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled || select.value === savedRole) return;

    const requestedRole = select.value;
    const restoreFocus = document.activeElement === save || document.activeElement === select;
    save.disabled = true;
    select.disabled = true;
    save.textContent = 'Saving…';
    feedback.classList.remove('users-feedback-error');
    feedback.textContent = 'Saving role…';

    try {
      const result = await requestJSON('/api/admin/users/role', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({email: account.email, role: requestedRole}),
      });
      if (result.email !== account.email || !roles.has(result.role) || typeof result.changed !== 'boolean') {
        throw new Error('Atlas could not confirm the new role. Reload the page to check.');
      }
      savedRole = result.role;
      select.value = savedRole;
      feedback.classList.remove('users-feedback-error');
      feedback.textContent = result.changed ? 'Role saved.' : 'Role already current.';
    } catch (error) {
      feedback.classList.add('users-feedback-error');
      feedback.textContent = error.message || 'The role could not be saved. Try again.';
    } finally {
      select.disabled = false;
      save.textContent = 'Save';
      save.disabled = select.value === savedRole;
      if (restoreFocus && document.activeElement === document.body) {
        (save.disabled ? select : save).focus();
      }
    }
  });

  form.append(select, save, feedback);
  return form;
}

function accountRow(account, currentEmail) {
  const row = document.createElement('tr');
  row.setAttribute('role', 'row');
  const email = document.createElement('th');
  email.setAttribute('role', 'rowheader');
  email.scope = 'row';
  email.textContent = account.email;

  const role = document.createElement('td');
  role.setAttribute('role', 'cell');
  if (account.email === currentEmail) {
    const ownAccount = document.createElement('span');
    ownAccount.className = 'users-own-account';
    ownAccount.textContent = 'Your account';
    email.append(ownAccount);
    role.textContent = roles.get(account.role);
  } else {
    role.append(editableRole(account));
  }
  row.append(email, role);
  return {email: account.email, row};
}

async function loadUsers() {
  status.textContent = 'Loading accounts…';
  retry.hidden = true;
  panel.hidden = true;
  try {
    const {currentEmail, users} = await requestJSON('/api/admin/users');
    if (typeof currentEmail !== 'string' || !Array.isArray(users) ||
        users.some(account => typeof account?.email !== 'string' || !roles.has(account.role))) {
      throw new Error('Atlas returned an incomplete account list.');
    }

    accountRows = users.map(account => accountRow(account, currentEmail));
    list.replaceChildren(...accountRows.map(account => account.row));
    panel.hidden = false;
    status.textContent = '';
    updateFilter();
  } catch (error) {
    status.textContent = error.message || 'The account list is unavailable.';
    retry.hidden = error.forbidden === true;
  }
}

filter.addEventListener('input', updateFilter);
retry.addEventListener('click', loadUsers);
loadUsers();
