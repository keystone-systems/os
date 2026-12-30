# Reduce publish output in interactive terminals

Completed targets clear their progress line. Stage summaries use eight
revision characters. Use `ks publish --verbose` to keep full manifest
locations. Authentication links remain usable, and CI and redirected
logs keep plain target counts. Signed revisions and storage paths still
use the full commit ID.

Eight publisher tests passed. A packaged pseudo-terminal run with simulated
credentials and uploads retained four summary lines for six targets.
No live cache writes or deployment were performed.

Observability: N/A
Product metrics: N/A
