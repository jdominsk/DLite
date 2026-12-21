# Distributed literature reviews

Use the literature catalogue for “have I reviewed this paper?” and review/PDF
location questions. Run the CLI from the configured checkout. The catalogue
defaults to `literature.sqlite` in the active DLite home. The CLI honors
`DLITE_HOME`, uses `~/.dlite` on new installations and finds existing
legacy registries automatically. Project DB placement stays unchanged.

```bash
python3 -m dlite.cli literature-reviews
python3 -m dlite.cli literature-find 'title words or DOI' --json
python3 -m dlite.cli literature-discover /user/supplied/review/root
python3 -m dlite.cli literature-import /selected/review --dry-run
python3 -m dlite.cli literature-import /selected/review
```

Consult existing PDF/note paths before downloading or repeating extraction.
Register only authorized review folders. Preserve local Markdown as the source
of scientific claims and user positions. Review depth and provisional membership
belong to each review's use of a paper. Exact identifiers can resolve paper
identity. Title similarity only suggests duplicates. Catalogue-only work does
not regenerate review reports/slides or alter the selected local corpus. See
the checkout's README section “Literature Catalogue” for metadata fields and
`literature-add-paper` enrichment examples.
