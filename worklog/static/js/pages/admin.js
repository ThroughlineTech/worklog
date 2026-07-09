// Page 6 (admin half): minimal panel to change the single admin password (docs/WORKFLOW.md
// Section 7 item 6 / ticket 27, Phase 4.4). This page is reachable only once already
// authenticated - worklog/web.py's AuthMiddleware gates the whole SPA mount, so simply landing
// on #/admin already proves a valid session; the form below additionally requires the CURRENT
// password ("re-auth on change" - see worklog/web.py's api_change_password() docstring for why
// a live session alone is not treated as sufficient proof for this one action).
//
// On success, every OTHER session is invalidated server-side (auth.delete_other_sessions); THIS
// session/tab is deliberately left signed in, so submitting this form can never lock the
// operator out of the page they just used - the success message says so explicitly rather than
// silently redirecting to the login page, which would look like the change failed.

import { api, ApiError } from "../api.js";

export function renderAdmin(params, query, root) {
  const title = document.createElement("h2");
  title.className = "page-title";
  title.textContent = "Admin";
  root.appendChild(title);

  const sub = document.createElement("p");
  sub.className = "page-sub";
  sub.textContent = "Change the admin password. Changing it signs out every other session (this one stays signed in).";
  root.appendChild(sub);

  const card = document.createElement("div");
  card.className = "stat-card admin-form";
  root.appendChild(card);

  const form = document.createElement("form");
  form.noValidate = true;

  function field(labelText, name, autocomplete) {
    const label = document.createElement("label");
    label.className = "admin-field";
    const span = document.createElement("span");
    span.textContent = labelText;
    label.appendChild(span);
    const input = document.createElement("input");
    input.type = "password";
    input.name = name;
    input.autocomplete = autocomplete;
    input.required = true;
    label.appendChild(input);
    form.appendChild(label);
    return input;
  }

  const currentInput = field("Current password", "current_password", "current-password");
  const newInput = field("New password", "new_password", "new-password");
  const confirmInput = field("Confirm new password", "confirm_password", "new-password");

  const submit = document.createElement("button");
  submit.type = "submit";
  submit.className = "table-toggle admin-submit";
  submit.textContent = "Change password";
  form.appendChild(submit);

  const message = document.createElement("div");
  message.className = "hint admin-message";
  form.appendChild(message);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    message.className = "hint admin-message";
    message.textContent = "";

    if (newInput.value.length < 8) {
      message.className = "error-note admin-message";
      message.textContent = "New password must be at least 8 characters.";
      return;
    }
    if (newInput.value !== confirmInput.value) {
      message.className = "error-note admin-message";
      message.textContent = "New password and confirmation do not match.";
      return;
    }

    submit.disabled = true;
    try {
      await api.changePassword(currentInput.value, newInput.value);
      message.className = "hint admin-message";
      message.textContent =
        "Password changed. Other sessions have been signed out; this one stays signed in.";
      form.reset();
    } catch (err) {
      message.className = "error-note admin-message";
      if (err instanceof ApiError && err.status === 401) {
        message.textContent = "Current password is incorrect.";
      } else if (err instanceof ApiError && err.status === 400) {
        message.textContent = err.detail || "New password was rejected.";
      } else {
        message.textContent = `Could not change password: ${err.message}`;
      }
    } finally {
      submit.disabled = false;
    }
  });

  card.appendChild(form);
}
