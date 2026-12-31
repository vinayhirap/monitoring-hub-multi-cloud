import test from "node:test";
import assert from "node:assert/strict";
import { buildLayout, traceTree } from "../topologyLayout.js";

const n = (resource_id, resource_type) => ({ resource_id, resource_type, name: resource_id });
const e = (s, t) => ({ source_resource_id: s, target_resource_id: t });
const at = (l, id) => l.groups.flatMap(g => g.members).find(m => m.resource_id === id);

test("WAF comes before the load balancer, and a disk sits beside its server", () => {
  const l = buildLayout(
    [n("disk-b", "ebs"), n("web-b", "ec2"), n("web-a", "ec2"), n("disk-a", "ebs"), n("alb", "elb"), n("waf", "wafv2"), n("key", "kms")],
    [e("waf", "alb"), e("alb", "web-a"), e("alb", "web-b"), e("web-a", "disk-a"), e("web-b", "disk-b")]);
  assert.deepEqual(l.columns.map(c => c.lane.key), ["protection", "entry", "compute", "data"]);
  assert.equal(l.groups.length, 1);
  for (const x of ["a", "b"]) assert.equal(at(l, `web-${x}`).row, at(l, `disk-${x}`).row);
  assert.equal(l.shelf[0].lane.key, "security");
});

test("no two cards share a cell; cycles and same-lane links are safe", () => {
  const l = buildLayout([n("a", "host"), n("b", "host"), n("c", "host")], [e("a", "b"), e("b", "c"), e("c", "a"), e("a", "c")]);
  const cells = l.groups.flatMap(g => g.members.map(m => `${m.col}:${m.row}`));
  assert.equal(new Set(cells).size, 3);
});

test("unknown network_* types are plumbing, not compute; missing ends become ghosts", () => {
  const l = buildLayout([n("bastion", "network_bastionhosts"), n("d", "managed_disk")], [e("gone", "d")]);
  assert.equal(l.shelf[0].lane.key, "connectivity");
  assert.equal(at(l, "gone").ghost, true);
});

test("selecting a resource traces the whole path up and down, without siblings", () => {
  const types = { waf: "wafv2", alb: "elb", a: "ec2", b: "ec2", da: "ebs", db: "ebs" };
  const edges = [e("waf", "alb"), e("alb", "a"), e("alb", "b"), e("a", "da"), e("b", "db")];
  const t = traceTree(edges, id => types[id], "a");
  assert.deepEqual([...t.nodes].sort(), ["a", "alb", "da", "waf"]);
  assert.equal(t.edges.size, 3);
  assert.deepEqual([...traceTree(edges, id => types[id], "waf").nodes].sort(), ["a", "alb", "b", "da", "db", "waf"]);
});

test("a disk -> server attachment is read server -> disk", () => {
  const types = { alb: "load_balancer", vm: "vm", d: "managed_disk" };
  const edges = [e("alb", "vm"), { ...e("d", "vm"), relationship_type: "attached_to" }];
  assert.deepEqual([...traceTree(edges, id => types[id], "alb").nodes].sort(), ["alb", "d", "vm"]);
});
