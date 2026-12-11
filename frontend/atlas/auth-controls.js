const signOut = document.querySelector('[data-atlas-sign-out]');
const message = document.querySelector('[data-atlas-auth-message]');
const roleLabel = document.querySelector('[data-atlas-role]');
const roleNames = {
  analyst: 'Analyst',
  outlook_viewer: 'Outlook Viewer',
  technical_administrator: 'Technical Administrator',
};

function showMessage(text) {
  message.textContent = text;
  message.hidden = !text;
}

async function loadAccountControl() {
  try {
    const response = await fetch('/api/auth/status');
    if (!response.ok) return;
    const status = await response.json();
    if (status.enabled === true) {
      if (status.authenticated === true) {
        signOut.hidden = false;
        if (roleLabel && Object.hasOwn(roleNames, status.role)) {
          roleLabel.textContent = roleNames[status.role];
          roleLabel.hidden = false;
        }
      } else {
        const next = new URLSearchParams({next: location.pathname});
        location.replace('/login?' + next);
      }
    }
  } catch {
    // The dashboard can still report an expired session through its data requests.
  }
}

signOut.addEventListener('click', async () => {
  signOut.disabled = true;
  showMessage('');
  try {
    const response = await fetch('/api/auth/logout', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    if (response.ok || response.status === 401) {
      location.replace('/login');
      return;
    }
  } catch {
    // Keep the control available if the request did not reach Atlas.
  }
  showMessage('Could not log out. Try again.');
  signOut.disabled = false;
});

loadAccountControl();
