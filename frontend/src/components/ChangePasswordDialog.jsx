// Change your own password while signed in. The server ends every other session and keeps this one.
import { useEffect, useRef, useState } from "react";
import "./ChangePasswordDialog.css";

const FIELDS = [
  ["current", "Current password", "current-password"],
  ["next", "New password (at least 8 characters)", "new-password"],
  ["confirm", "Confirm new password", "new-password"],
];

export default function ChangePasswordDialog({ username, onClose }) {
  const [values, setValues] = useState({ current: "", next: "", confirm: "" });
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState(false);
  const boxRef = useRef(null);

  useEffect(() => {
    const opener = document.activeElement;
    return () => { if (opener && opener.isConnected) opener.focus(); };
  }, []);

  useEffect(() => { boxRef.current?.querySelector(done ? ".cpw-primary" : "input[type=password], input[type=text]:not([readonly])")?.focus(); }, [done]);

  function onKeyDown(e) {
    if (e.key === "Escape" && !busy) { onClose(); return; }
    if (e.key !== "Tab") return;
    // keep keyboard focus inside the dialog
    const items = [...boxRef.current.querySelectorAll("input:not([tabindex='-1']):not(:disabled), button:not(:disabled)")];
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  async function submit(e) {
    e.preventDefault();
    if (busy) return;
    const current = values.current.trim(), next = values.next.trim();
    if (!current || !next) { setError("Fill in all three fields."); return; }
    if (next.length < 8) { setError("The new password must be at least 8 characters."); return; }
    if (next !== values.confirm.trim()) { setError("The new passwords don't match."); return; }
    if (next === current) { setError("The new password must be different from the current one."); return; }
    setBusy(true); setError("");
    try {
      const res = await fetch("/api/auth/change-password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current_password: current, new_password: next }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(typeof data.detail === "string" ? data.detail : "Could not change the password.");
      }
      setDone(true);
    } catch (err) {
      setError(err instanceof TypeError ? "Can't reach the server. Try again." : err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="cpw-overlay" onMouseDown={e => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <div className="cpw" role="dialog" aria-modal="true" aria-labelledby="cpw-title" ref={boxRef} onKeyDown={onKeyDown}>
        <h2 id="cpw-title">Change password</h2>
        {done ? (
          <>
            <p role="status">Password changed. Your other sessions have been signed out.</p>
            <div className="cpw-actions">
              <button type="button" className="cpw-btn cpw-primary" onClick={onClose}>Done</button>
            </div>
          </>
        ) : (
          <form onSubmit={submit} noValidate>
            {/* lets password managers attach the new password to the right account */}
            <input type="text" name="username" autoComplete="username" value={username} readOnly hidden />
            {FIELDS.map(([key, label, autoComplete]) => (
              <label key={key}>
                <span>{label}</span>
                <input type={show ? "text" : "password"} autoComplete={autoComplete} value={values[key]} disabled={busy}
                  onChange={e => { setValues(v => ({ ...v, [key]: e.target.value })); setError(""); }} />
              </label>
            ))}
            <label className="cpw-show">
              <input type="checkbox" checked={show} onChange={e => setShow(e.target.checked)} />
              <span>Show passwords</span>
            </label>
            {error && <p className="cpw-error" role="alert">{error}</p>}
            <div className="cpw-actions">
              <button type="button" className="cpw-btn" onClick={onClose} disabled={busy}>Cancel</button>
              <button type="submit" className="cpw-btn cpw-primary" disabled={busy}>{busy ? "Saving…" : "Change password"}</button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
