FIXTURE, not a benchmark task. Scaffolding for polyglot/bin/{materialize,check}.py on real units of open-circle/valibot#1457
(shared _formatCase core -> four case transformation actions). The PR is a fan-out (depth 2): the fixture is checked with
--allow-shallow to exercise the flow-graph experiments, and the same chain without the flag shows the checker rejecting the shape.
