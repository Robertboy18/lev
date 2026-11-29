# Stable revision replay

This sample contains 43 Physlib and seven CSLib first-parent edits. The selector inspects a fixed 140-pair window per repository, preserves chronological order and considers only adjacent commits that both declare the benchmark toolchain. It records missing manifests, dependency changes, out-of-cohort revisions and the chronological limit in `census.json`. Selection happens before measuring any edit.

Each project directory contains its acquisition tip in `census.json` and its pinned input pairs in `projects.json`. The driver builds the parent before timing the transition to its child. It retains ordinary Lake outputs and reuses dependency work between compatible revisions. Each successful edit has a stock freshness check. The history verdict `built_and_current` covers the declared targets. It carries no independent kernel or challenge verdict.

Inside an appropriately sized Slurm CPU allocation, run the following from the Lev checkout. Substitute the project's recorded tip, shared preparation store and result directory.

```sh
python3 scripts/bench-lakefleet.py history --projects benchmarks/lakefleet/history/cslib/projects.json \
  --tip 8b510d014295ed2c2334a379a7c96561a1603dc4 --window 140 \
  --system fleet --nodes 2 --cpus 4 --lev "$PWD/target/debug/lev" \
  --store "$SHARED/lakefleet/store" --out "$SHARED/lakefleet/runs"
```

With `--submit-site SITE.json` the same command reserves its worst-case cost in the campaign ledger and submits through Slurm. Use `--resume HISTORY_DIRECTORY` with the same sample, tip and resource shape to continue an inactive trial. Previously successful rows are preserved. Each retry writes a separate attempt directory. Run `python3 scripts/analyze-lakefleet.py histories STOCK_DIRECTORY FLEET_DIRECTORY CENSUS.json` to check the sample and paired generations and reproduce per-revision results. `package --kind history` preserves the pinned inputs, logs and partial attempts. Final accounting is available with `python3 scripts/bench-lakefleet.py settle "$SHARED/lakefleet/runs"`.
