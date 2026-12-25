"use strict";
/* Signing in, when it is on (python main.py people). The server checks every request; hiding a button here only saves
   someone a refusal. */

/* True when the page may load: sign-in is off, or someone is signed in. */
async function loadSession() {
  const s = await api("/api/session");
  if (s.sign_in && !s.name) { showSignIn(); return false; }
  if (!s.sign_in) return true;
  document.body.dataset.role = s.role;
  approverInput.value = s.name;     // the server records this name whatever the page sends
  approverInput.readOnly = true;
  const box = document.createElement("div");
  box.className = "account";
  box.innerHTML = `<span>${esc(s.name)} <small>${esc(s.role)}</small></span><button type="button">Sign out</button>`;
  $("button", box).addEventListener("click", async () => {
    try { await api("/api/session", { method: "DELETE" }); } catch (x) { toast(x.message, true); return; }
    location.reload();
  });
  $(".masthead .bar").append(box);
  return true;
}

function showSignIn() {
  if ($("#sign-in")) return;
  stopPolling();
  state.runId = null;
  state.info = null;
  $(".account")?.remove();
  if ($("#evidence").open) $("#evidence").close();
  document.title = "Sign in | SettleBot";
  main.innerHTML = `
    <form id="sign-in" class="panel sign-in">
      <h1>Sign in</h1>
      <p class="hint">Your name is recorded with every decision you make.</p>
      <label class="field"><span>Name</span><input name="name" autocomplete="username" required maxlength="60"></label>
      <label class="field"><span>Password</span><input name="password" type="password" autocomplete="current-password" required maxlength="200"></label>
      <p class="form-error" role="alert"></p>
      <button class="primary" type="submit">Sign in</button>
    </form>`;
  const form = $("#sign-in"), button = $("button", form), error = $(".form-error", form);
  form.elements.name.focus();
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    error.textContent = "";
    button.disabled = true;
    try {
      await api("/api/session", { method: "POST", body: JSON.stringify({ name: form.elements.name.value, password: form.elements.password.value }) });
      location.reload();
    } catch (x) {
      error.textContent = x.message;
      button.disabled = false;
      form.elements.password.select();
    }
  });
}
