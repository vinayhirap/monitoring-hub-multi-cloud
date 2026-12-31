// A full resource id that never hides anything: the short name on top, the whole id wrapped below it, and a copy button.
// Azure ids run past 200 characters, so cutting them off with "..." hid exactly the part that tells resources apart.
import { useState } from "react";
import { copyText } from "../utils/copyText";
import "./ResourceId.css";

export default function ResourceId({ id, name }) {
  const [copied, setCopied] = useState(false);
  const full = String(id || "");
  const short = name || full.replace(/\/+$/, "").split("/").pop();
  const copy = async e => {
    e.stopPropagation();
    if (await copyText(full)) { setCopied(true); setTimeout(() => setCopied(false), 1500); }
  };
  return (
    <div className="rid">
      {short !== full && <div className="rid-name">{short}</div>}
      <div className="rid-full">{full}</div>
      <button type="button" className="rid-copy" onClick={copy}>{copied ? "Copied" : "Copy ID"}</button>
    </div>
  );
}
