// Single source of truth for the provider order and names used by the scope picker, Overview and onboarding.
export const PROVIDERS = [
  { id: "aws",    label: "AWS" },
  { id: "azure",  label: "Azure" },
  { id: "gcp",    label: "GCP" },
  { id: "onprem", label: "On-Prem" },
];

export const PROVIDER_LABEL = Object.fromEntries(PROVIDERS.map(p => [p.id, p.label]));

export const SERVICE_LABEL = { netdevice: "Network Devices", netcheck: "Service Checks", host: "Servers" };

export const providerOf = row => row?.provider || "aws";

/** [{id, label, items}] in PROVIDERS order, only for providers that have at least one item.
 *  Items keep their incoming order, sorted by name within a provider. */
export function groupByProvider(items, nameOf = i => i.account_name || "") {
  return PROVIDERS
    .map(p => ({ ...p, items: items.filter(i => providerOf(i) === p.id).sort((a, b) => nameOf(a).localeCompare(nameOf(b))) }))
    .filter(p => p.items.length);
}
