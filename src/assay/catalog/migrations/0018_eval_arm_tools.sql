-- What each arm of a run named as its tools (assay.eval.tools): the MCP servers, the hooks and
-- the extra arguments the arm gave its harness, in their canonical form, or "none" where the arm
-- named none. One row for each arm a run recorded after the table existed, written when the run
-- is made. No row for an arm recorded before, nor for one whose run was planned by a version
-- that kept none: of such an arm nothing is said of any tools.
CREATE TABLE eval_arm_tools (
  run_id TEXT NOT NULL,
  arm_id TEXT NOT NULL,
  tools_json TEXT NOT NULL,
  PRIMARY KEY (run_id, arm_id)
);
