import test from "node:test";
import assert from "node:assert/strict";
import { groupByProvider, providerOf } from "../providers.js";

test("only providers with accounts appear, in fixed order, names sorted", () => {
  const out = groupByProvider([
    { account_name: "Pune DC", provider: "onprem" },
    { account_name: "Zeta" },
    { account_name: "Azure-Demo", provider: "azure" },
    { account_name: "Alpha", provider: "aws" },
    { account_name: "Mumbai DC", provider: "onprem" },
  ]);
  assert.deepEqual(out.map(g => g.id), ["aws", "azure", "onprem"]);
  assert.deepEqual(out[0].items.map(i => i.account_name), ["Alpha", "Zeta"]);
  assert.deepEqual(out[2].items.map(i => i.account_name), ["Mumbai DC", "Pune DC"]);
});

test("a row without a provider is AWS (payload cached before the field existed)", () => {
  assert.equal(providerOf({}), "aws");
});
