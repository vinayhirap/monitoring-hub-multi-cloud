/** The ids one `?resource=` value can appear as in a live row: the value itself, and the short name inside an ARN
 *  (load balancer ".../loadbalancer/app/NAME/id", ECS ".../cluster/SERVICE", "...:function:NAME", "...:db:NAME"). */
export function resourceCandidates(resource) {
  const text = String(resource || "");
  if (!text) return [];
  const out = [text];
  if (text.startsWith("arn:")) {
    const lb = text.match(/loadbalancer\/(?:app|net|gwy)\/([^/]+)\//);
    out.push(lb ? lb[1] : text.split(/[/:]/).pop());
  } else if (text.includes("/")) {
    out.push(text.split("/").pop());
  }
  return out;
}
