import test from "node:test";
import assert from "node:assert/strict";
import { buildLayout } from "../topologyLayout.js";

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
