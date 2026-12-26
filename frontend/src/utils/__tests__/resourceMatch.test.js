import test from "node:test";
import assert from "node:assert/strict";
import { resourceCandidates } from "../resourceMatch.js";

test("a stored ARN also matches the short name a live row uses", () => {
  assert.ok(resourceCandidates("arn:aws:elasticloadbalancing:ap-south-1:1:loadbalancer/app/xrai-alb/ab12").includes("xrai-alb"));
  assert.ok(resourceCandidates("arn:aws:ecs:ap-south-1:1:service/prod/api").includes("api"));
  assert.ok(resourceCandidates("arn:aws:lambda:ap-south-1:1:function:resize").includes("resize"));
  assert.deepEqual(resourceCandidates("i-0abc"), ["i-0abc"]);
  assert.deepEqual(resourceCandidates(""), []);
});
