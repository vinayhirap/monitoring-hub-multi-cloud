import test from "node:test";
import assert from "node:assert/strict";
import { tracePath, describePath, flowEdges, observations } from "../networkPath.js";

const route = (destination, target, target_kind) => ({ destination, target, target_kind });
const res = (id, subnet_ids = [], sg_ids = []) => ({ id, name: id, type: "x", vpc_id: subnet_ids.length ? "vpc" : null, subnet_ids, sg_ids });
const map = {
  vpcs: [{ id: "vpc",
    subnets: [{ id: "pub", name: "pub", route_table_id: "rt-pub" }, { id: "app", name: "app", route_table_id: "rt-app" }],
    route_tables: [{ id: "rt-pub", name: "rt-pub", routes: [route("0.0.0.0/0", "igw", "igw")] },
                   { id: "rt-app", name: "rt-app", routes: [route("10.0.0.0/16", "local", "local"), route("0.0.0.0/0", "nat", "natgw")] }],
    gateways: [{ id: "igw", kind: "igw", name: "igw" }, { id: "nat", kind: "natgw", name: "nat", subnet_id: "pub" }] }],
  resources: [res("fn", ["app"], ["sg1"]), res("other", ["app"]), res("queue")],
  links: [{ source: "queue", target: "fn", label: "event source" }],
};

test("a lambda lights up subnet, route table, NAT, its public subnet, IGW and its trigger, not its neighbour", () => {
  const hit = tracePath(map, "fn");
  for (const id of ["fn", "app", "rt-app", "nat", "pub", "rt-pub", "igw", "queue", "sg1", "vpc"]) assert.ok(hit.has(id), id);
  assert.ok(!hit.has("other"));
});

test("selecting the NAT gateway shows who goes out through it", () => {
  const hit = tracePath(map, "nat");
  for (const id of ["nat", "pub", "igw", "rt-app", "app", "fn", "other"]) assert.ok(hit.has(id), id);
});

test("path text names the way out", () => {
  assert.match(describePath(map, "fn")[0], /app .*rt-app .*NATGW nat then igw/);
  assert.match(describePath(map, "queue")[0], /Not attached/);
});

test("flow arrows go lambda -> NAT -> IGW -> internet, with the trigger as a link", () => {
  const edges = flowEdges(map, "fn").map(e => `${e.kind}:${e.from}>${e.to}`);
  assert.deepEqual(edges.sort(), ["link:queue>fn", "out:fn@app>nat", "out:igw>internet:vpc", "out:nat>igw"]);
});

test("a dead route is reported and not followed", () => {
  const broken = structuredClone(map);
  broken.vpcs[0].route_tables[0].routes[0].state = "blackhole";
  assert.ok(!tracePath(broken, "pub").has("igw"));
  assert.match(observations(broken, broken.vpcs[0])[0].text, /dead route/);
});
