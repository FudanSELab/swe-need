FIXTURE, not a benchmark task. Scaffolding for bin/{materialize,check}.py on real units of open-circle/valibot#1457
(shared _formatCase core -> four case transformation actions). Because the PR is a fan-out (depth 2),
running materialize.py and check.py on it exercises flow-shape rejection as well as variant checks.
