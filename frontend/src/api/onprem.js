// /api/onprem/* -- network devices and service checks (app/api/onprem.py). 404 = HOST_AGENT_ENABLED is off.
import { apiFetch } from "./api";

const j = (method, body) => ({ method, body: body === undefined ? undefined : JSON.stringify(body) });

export const listTargets  = () => apiFetch("/api/onprem/targets");
export const listEvents   = () => apiFetch("/api/onprem/events");
export const listFlows    = () => apiFetch("/api/onprem/flows");
export const listCollectors = () => apiFetch("/api/onprem/collectors");
export const listScans    = () => apiFetch("/api/onprem/scans");
export const requestScan  = body => apiFetch("/api/onprem/scans", j("POST", body));
export const listHosts    = () => apiFetch("/api/onprem/hosts");
export const setHostParent = (id, parent_id) =>
  apiFetch(`/api/onprem/hosts/${encodeURIComponent(id)}/parent`, j("PUT", { parent_id }));
export const createTarget = d => apiFetch("/api/onprem/targets", j("POST", d));
export const updateTarget = (id, d) => apiFetch(`/api/onprem/targets/${encodeURIComponent(id)}`, j("PUT", d));
export const deleteTarget = id => apiFetch(`/api/onprem/targets/${encodeURIComponent(id)}`, j("DELETE"));
